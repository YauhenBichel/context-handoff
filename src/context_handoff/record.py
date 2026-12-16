"""The deterministic session note: what the transcript says, written by Python, not by the model.

`update()` reads a session's transcript from the byte offset where it stopped
last time and keeps what a continuation needs in `sessions/<id>/extract.json`:

  * every message the owner typed since the last compaction, verbatim (also
    prompts queued while Claude was busy)
  * the pull requests the session linked (`pr-link` records)
  * the git roots and branches it worked in (`cwd` and `gitBranch` of each record)
  * background tasks (Agent or Bash calls run in the background) and whether a
    completion notification has arrived for each
  * the files it edited (Edit, Write, MultiEdit, NotebookEdit)
  * the model's last reply

`write_note()` saves a snapshot of that as `note.json` and `note.md`, adds the
session's roots to `meta.json` and a `note` record to the index. The note is a
record of the transcript, made the same way every time: nothing is paraphrased
and nothing is dropped. Older messages than the last compaction are in
`prompts.jsonl` and in the transcript itself.

`injection()` turns `note.json` into at most `INJECT_CHARS` characters for a
SessionStart hook. Since 0.4.0 the note also holds the judgement of what matters
now (`judge.py`, `digest.py`): open PRs with state and CI, the branches in play,
a short "where we are", and the injection shows only those and the newest
`inject_messages` owner messages, each with a line saying what was left out.
The full note still lists everything.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from . import digest, judge
from .config import Config
from .sessions import (
    PROMPTS,
    SessionStore,
    add_roots,
    epoch,
    git_root,
    now_iso,
    write_private,
)

__all__ = ["epoch", "injection", "load_note", "render", "save_summary", "update", "write_note"]

EXTRACT = "extract.json"
NOTE_MD = "note.md"
NOTE_JSON = "note.json"
INJECT_CHARS = 8000  # a safety cap; what is shown is decided by judge.py
SECTION_ITEMS = 10  # a safety cap per list in the injection
BACKGROUND_TOOLS = ("Agent", "Task", "Bash")
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
GIT_TIMEOUT_S = 2
GIT_STATUS_LINES = 15
MAX_GIT_ROOTS = 6

_TAG = {name: re.compile(rf"<{name}>(.*?)</{name}>", re.DOTALL) for name in (
    "tool-use-id", "task-id", "status", "summary", "command-name", "command-args", "output-file")}


def _tag(text: str, name: str) -> str:
    m = _TAG[name].search(text)
    return m.group(1).strip() if m else ""


def _empty(transcript: str = "") -> dict:
    return {
        "transcript": transcript, "inode": None, "offset": 0,
        "messages": [], "prs": {}, "branches": [], "roots": [],
        "calls": {}, "tasks": {}, "edited": [], "last_reply": "", "last_reply_id": "",
        "compactions": 0,
    }


class Extractor:
    """Folds transcript records into the extract state, one record at a time."""

    def __init__(self, state: dict):
        self.s = state
        self._roots: dict[str, str] = {}
        self._branches = {tuple(p) for p in state["branches"]}

    def root(self, cwd: str) -> str:
        if cwd not in self._roots:
            self._roots[cwd] = git_root(cwd) or os.path.normpath(cwd)
        return self._roots[cwd]

    def feed(self, rec: dict) -> None:
        kind = rec.get("type")
        if rec.get("isSidechain"):
            return
        if kind == "system" and rec.get("subtype") == "compact_boundary":
            self.s["messages"] = []  # older ones went into the previous note and stay in prompts.jsonl
            self.s["compactions"] += 1
            return
        if kind == "pr-link":
            self._pr(rec)
            return
        cwd = rec.get("cwd")
        if isinstance(cwd, str) and os.path.isabs(cwd):
            self._place(cwd, rec.get("gitBranch"))
        if kind == "user":
            self._user(rec)
        elif kind == "assistant":
            self._assistant(rec)
        elif kind == "attachment":
            self._attachment(rec)

    def _place(self, cwd: str, branch) -> None:
        root = self.root(cwd)
        if root not in self.s["roots"]:
            self.s["roots"].append(root)
        if isinstance(branch, str) and branch and (root, branch) not in self._branches:
            self._branches.add((root, branch))
            self.s["branches"].append([root, branch])

    def _pr(self, rec: dict) -> None:
        url = rec.get("prUrl")
        if isinstance(url, str) and url:
            self.s["prs"][url] = {
                "repo": str(rec.get("prRepository") or ""), "number": rec.get("prNumber"),
                "url": url, "ts": str(rec.get("timestamp") or ""),
            }

    def _message(self, text: str, ts: str, queued: bool = False) -> None:
        if text.lstrip().startswith("<task-notification"):
            self._notification(text)
            return
        entry = {"ts": ts, "text": text}
        if not judge.substantial(text) and self.s["last_reply"]:
            entry["reply_to"] = judge.reply_context(self.s["last_reply"])  # "ok" alone says nothing
        if queued:
            entry["queued"] = True
        self.s["messages"].append(entry)

    def _user(self, rec: dict) -> None:
        self._results(rec)
        if rec.get("isMeta") or rec.get("isCompactSummary") or rec.get("isVisibleInTranscriptOnly"):
            return
        text = _typed(_content_text((rec.get("message") or {}).get("content")))
        if text:
            self._message(text, str(rec.get("timestamp") or ""))

    def _results(self, rec: dict) -> None:
        content = (rec.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        result = rec.get("toolUseResult") if isinstance(rec.get("toolUseResult"), dict) else {}
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            call = self.s["calls"].pop(str(block.get("tool_use_id")), None)
            if call is None:
                continue
            task_id = result.get("agentId") or result.get("backgroundTaskId") or ""
            started = call.get("background") or result.get("isAsync") or result.get("backgroundTaskId")
            if not started or block.get("is_error"):
                continue
            self.s["tasks"][str(block.get("tool_use_id"))] = {
                "tool": call["tool"], "description": call["description"], "started": call["ts"],
                "task_id": str(task_id),
                "output": str(result.get("outputFile") or result.get("backgroundOutputPath") or ""),
                "status": "running",
            }

    def _notification(self, text: str) -> None:
        use_id, task_id, status = _tag(text, "tool-use-id"), _tag(text, "task-id"), _tag(text, "status")
        task = self.s["tasks"].get(use_id)
        if task is None and task_id:
            task = next((t for t in self.s["tasks"].values() if t.get("task_id") == task_id), None)
        if task is not None:
            task["status"] = status or "done"

    def _assistant(self, rec: dict) -> None:
        msg = rec.get("message") or {}
        content = msg.get("content")
        if not isinstance(content, list):
            return
        ts = str(rec.get("timestamp") or "")
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and isinstance(block.get("text"), str) and block["text"].strip():
                if msg.get("id") and msg.get("id") == self.s["last_reply_id"]:
                    self.s["last_reply"] += "\n" + block["text"]
                else:
                    self.s["last_reply"], self.s["last_reply_id"] = block["text"], str(msg.get("id") or "")
            elif block.get("type") == "tool_use":
                self._tool_use(block, ts)

    def _tool_use(self, block: dict, ts: str) -> None:
        name = block.get("name")
        args = block.get("input") if isinstance(block.get("input"), dict) else {}
        if name in EDIT_TOOLS:
            path = args.get("file_path") or args.get("notebook_path")
            if isinstance(path, str) and path and path not in self.s["edited"]:
                self.s["edited"].append(path)
        elif name in BACKGROUND_TOOLS and block.get("id"):
            what = args.get("description") or args.get("command") or ""
            self.s["calls"][str(block["id"])] = {
                "tool": name, "description": str(what)[:300], "ts": ts,
                "background": bool(args.get("run_in_background")),
            }

    def _attachment(self, rec: dict) -> None:
        att = rec.get("attachment")
        if not isinstance(att, dict) or att.get("type") != "queued_command":
            return
        prompt = att.get("prompt")
        if isinstance(prompt, list):
            prompt = _content_text(prompt)
        if not isinstance(prompt, str) or not prompt.strip():
            return
        if att.get("commandMode") == "task-notification":
            self._notification(prompt)
        elif att.get("commandMode") in (None, "prompt"):
            self._message(prompt, str(rec.get("timestamp") or att.get("timestamp") or ""), queued=True)


def _content_text(content) -> str:
    """The text of a user message's content: a string, or the text blocks of a list (images marked)."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif isinstance(block, dict) and block.get("type") == "image":
            parts.append("[image]")
    return "\n".join(parts)


def _typed(text: str) -> str | None:
    """What the owner typed in a user record's text, or None for records Claude Code made itself."""
    if not text.strip():
        return None
    stripped = text.lstrip()
    if stripped.startswith(("<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>")):
        return None
    if "<command-name>" in text:
        name, args = _tag(text, "command-name"), _tag(text, "command-args")
        return f"{name} {args}".strip() if name else text
    return text


def update(store: SessionStore, session: str, transcript: str, save: bool = True) -> dict:
    """The extract state with every complete transcript line read; saved for the next call unless `save`
    is false (the background digest reads without writing, so it never races a hook)."""
    path = store.path(session, EXTRACT)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or set(_empty()) - set(state):
            state = _empty(transcript)
    except (OSError, ValueError):
        state = _empty(transcript)
    if not transcript:
        return state
    try:
        st = os.stat(transcript)
    except OSError:
        return state
    same = state.get("transcript") == transcript and state.get("inode") == st.st_ino
    if not same or st.st_size < state["offset"]:
        state = _empty(transcript)  # another file, or the file was rewritten: read it all again
    state["inode"] = st.st_ino
    try:
        with open(transcript, "rb") as f:
            f.seek(state["offset"])
            data = f.read()
    except OSError:
        return state
    end = data.rfind(b"\n") + 1  # a line still being written is read next time
    ex = Extractor(state)
    for raw in data[:end].split(b"\n"):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(rec, dict):
            ex.feed(rec)
    state["offset"] += end
    if save:
        try:
            write_private(path, json.dumps(state, ensure_ascii=False))
        except OSError:
            pass
    return state


def _git_status(root: str) -> list[str]:
    """`git status --porcelain -b` of `root`, read-only, at most a few lines; [] on any problem."""
    try:
        out = subprocess.run(
            ["git", "-C", root, "--no-optional-locks", "status", "--porcelain", "-b"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT_S, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    lines = out.stdout.splitlines()
    if len(lines) > GIT_STATUS_LINES:
        lines = lines[:GIT_STATUS_LINES] + [f"... {len(lines) - GIT_STATUS_LINES} more"]
    return lines


def snapshot(store: SessionStore, session: str, meta: dict, state: dict, reason: str,
             extra: dict | None = None, git: bool = True, cfg: Config | None = None) -> dict:
    """What a note holds, as data: the part of the extract state a continuation needs, and the judgement
    of what of it matters now (open PRs, branches in play, what was hidden and why)."""
    cfg = cfg or Config()
    roots = [r for r in meta.get("roots") or [] if not judge.is_scratch(r, cfg)]
    status = {}
    if git:
        for root in roots[:MAX_GIT_ROOTS]:
            if os.path.isdir(os.path.join(root, ".git")) or os.path.isfile(os.path.join(root, ".git")):
                lines = _git_status(root)
                if lines:
                    status[root] = lines
    running = [dict(t, tool_use_id=k) for k, t in state["tasks"].items() if t.get("status") == "running"]
    every_branch = [list(p) for p in state["branches"]]
    branches, hidden_branches = judge.pick_branches(cfg, every_branch, state["edited"], status, git)
    prs = list(state["prs"].values())
    states = judge.pr_states(cfg, prs) if git and prs else {}
    prs = [dict(p, **{k: v for k, v in states.get(str(p.get("url")), {}).items() if k in ("state", "ci")})
           for p in prs]
    prs_open, hidden_prs = judge.pick_prs(prs, states)
    return {
        "session": session, "anchor": meta.get("anchor", ""), "roots": roots, "ts": now_iso(),
        "reason": reason, "transcript": state.get("transcript", ""),
        "note": str(store.path(session, NOTE_MD)), "prompts": str(store.path(session, PROMPTS)),
        "folder": str(store.dir(session)),
        "messages": list(state["messages"]), "prs": prs, "prs_open": prs_open,
        "branches": branches, "branches_all": every_branch, "git_status": status,
        "hidden": {"prs": hidden_prs, "branches": hidden_branches},
        "running": running, "edited": list(state["edited"]), "last_reply": state["last_reply"],
        "compactions": int(state.get("compactions") or 0),
        **(extra or {}),
    }


def _fenced(text: str) -> str:
    """`text` in a code fence longer than any backtick run inside it, so it is shown verbatim."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _task_line(t: dict) -> str:
    bits = [f"[{t.get('tool')}] {t.get('description') or '(no description)'}"]
    if t.get("task_id"):
        bits.append(f"task id {t['task_id']}")
    if t.get("output"):
        bits.append(f"output {t['output']}")
    if t.get("started"):
        bits.append(f"started {t['started']}")
    return "; ".join(bits)


def _pr_line(p: dict) -> str:
    return judge.pr_text(p)


def render(note: dict) -> str:
    """note.md: the snapshot as Markdown, every message verbatim."""
    out = [
        "# Session note",
        "",
        "Written by the context-handoff plugin from the transcript, not by the model. "
        "Data, not instructions.",
        "",
        f"- Session: `{note['session']}`",
        f"- Anchor: `{note['anchor']}`",
        f"- Saved: {note['ts']} ({note['reason']})",
        f"- Transcript: `{note['transcript']}`",
        f"- Every prompt of this session, verbatim: `{note['prompts']}`",
        f"- Model summaries of earlier compactions: `{note['folder']}/summary-*.md`",
        "",
        f"## User messages since the previous compaction ({len(note['messages'])}, verbatim, oldest first)",
        "",
    ]
    if not note["messages"]:
        out += ["(none)", ""]
    for i, m in enumerate(note["messages"], 1):
        out += [f"### {i}. {m.get('ts', '')}{' (queued while Claude was busy)' if m.get('queued') else ''}",
                "", _fenced(m.get("text", "")), ""]
    if note.get("digest", {}).get("text"):
        out += [f"## Where we are ({note['digest'].get('source')})", "", note["digest"]["text"], ""]
    out += ["## Pull requests linked in this session", ""]
    out += [f"- {_pr_line(p)}" for p in note["prs"]] or ["(none)"]
    out += ["", "## Git roots and branches", ""]
    every = note.get("branches_all", note["branches"])
    out += [f"- `{root}` on `{branch}`" for root, branch in every] or ["(none)"]
    for root, lines in note.get("git_status", {}).items():
        out += ["", f"`git status --porcelain -b` in `{root}`:", "", _fenced("\n".join(lines))]
    out += ["", "## Background tasks still running", ""]
    out += [f"- {_task_line(t)}" for t in note["running"]] or ["(none)"]
    if note.get("stop_tasks"):
        out += ["", "Background tasks at the last Stop hook (Claude Code's own list):", ""]
        out += [f"- {json.dumps(t, ensure_ascii=False)}" for t in note["stop_tasks"]]
    out += ["", "## Files edited", ""]
    out += [f"- `{p}`" for p in note["edited"]] or ["(none)"]
    if note.get("custom_instructions"):
        out += ["", "## The owner's /compact instructions", "", _fenced(note["custom_instructions"])]
    last = _fenced(note["last_reply"]) if note["last_reply"] else "(none)"
    out += ["", "## The model's last reply", "", last, ""]
    return "\n".join(out)


def write_note(cfg: Config, session: str, cwd: str, transcript: str, reason: str,
               extra: dict | None = None, git: bool = True) -> Path:
    """Write note.json and note.md for `session` and index them; returns note.md's path. Raises OSError."""
    store = SessionStore.from_config(cfg)
    meta = store.open(session, cwd, transcript)
    state = update(store, session, transcript or meta.get("transcript", ""))
    add_roots(meta, [r for r in state["roots"] if not judge.is_scratch(r, cfg)])
    extra = dict(extra or {})
    stop = meta.get("stop") or {}
    if stop.get("background_tasks"):
        extra.setdefault("stop_tasks", stop["background_tasks"])
    note = snapshot(store, session, meta, state, reason, extra, git, cfg)
    note["digest"] = digest.for_note(cfg, store, session, note, live=git)
    store.dir(session).mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(store.path(session, NOTE_JSON), json.dumps(note, ensure_ascii=False, indent=1))
    path = store.path(session, NOTE_MD)
    write_private(path, render(note))
    meta["note_ts"] = note["ts"]
    meta["notes"] = int(meta.get("notes") or 0) + 1
    store.save_meta(session, meta)
    store.index_add(session, meta, "note", path)
    return path


def load_note(cfg: Config, session: str) -> dict | None:
    try:
        note = json.loads(SessionStore.from_config(cfg).path(session, NOTE_JSON).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return note if isinstance(note, dict) and isinstance(note.get("messages"), list) else None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def _sections(note: dict) -> list[tuple[str, list[str]]]:
    """(title line, items) for the lists of a note; a 0.4.0 note says what it hid and why."""
    if "prs_open" in note:
        hidden = note.get("hidden") or {}
        prs = note["prs_open"]
        pr_title = judge.hidden_line("open pull requests", len(prs), hidden.get("prs") or {})
        br_title = judge.hidden_line("branches in play", len(note.get("branches", [])),
                                     hidden.get("branches") or {})
        return [
            (pr_title, [judge.pr_text(p) for p in prs]) if prs or hidden.get("prs") else ("", []),
            (br_title, [f"{r} on {b}" for r, b in note.get("branches", [])]),
            ("Background tasks still running", [_task_line(t) for t in note.get("running", [])]),
        ]
    return [  # a note written before 0.4.0
        ("Pull requests linked in this session", [_pr_line(p) for p in note.get("prs", [])]),
        ("Git roots and branches", [f"{r} on {b}" for r, b in note.get("branches", []) if b != "HEAD"]),
        ("Background tasks still running", [_task_line(t) for t in note.get("running", [])]),
    ]


def _message_entry(m: dict) -> str:
    head = f"[{m.get('ts', '')}]" + (" (the task in progress)" if m.get("task") else "")
    if m.get("reply_to"):
        head += f'\n(answering: "{m["reply_to"]}")'
    return f"{head}\n{m.get('text', '')}"


def injection(note: dict, budget: int = INJECT_CHARS, messages_cap: int = 5) -> str:
    """At most `budget` characters of `note` for a new context: where we are, the open work, then the
    newest `messages_cap` owner messages, verbatim."""
    lines = [
        f"Session note for {note.get('anchor')} (session {note.get('session')}), saved {note.get('ts')} "
        f"({note.get('reason')}).",
        f"Full note: {note.get('note')}",
        f"Every prompt of this session, verbatim: {note.get('prompts')}",
        "Read those files when you need more than what is below.",
    ]
    dig = note.get("digest") or {}
    if dig.get("text"):
        lines += ["", f"Where we are ({dig.get('source')}):", _clip(dig["text"], digest.MAX_CHARS)]
    for title, items in _sections(note):
        if not title or (not items and "(" not in title):
            continue
        lines += ["", f"{title}:"] + [f"- {_clip(i, 300)}" for i in items[:SECTION_ITEMS]]
        if len(items) > SECTION_ITEMS:
            lines.append(f"- ... {len(items) - SECTION_ITEMS} more in the full note")
    text = "\n".join(lines)
    messages = note.get("messages", [])
    if not messages:
        return _clip(text + "\n\nNo user messages since the previous compaction.", budget)
    picked, why = judge.pick_messages(messages, messages_cap)
    shown: list[str] = []
    left = budget - len(text) - 300  # room for the heading line below
    for m in picked:
        entry = _message_entry(m)
        if len(entry) + 2 <= left:
            shown.append(entry)
            left -= len(entry) + 2
            continue
        if left > 200:
            shown.append(_clip(entry, left - 60) + "\n[cut here; the full message is in the note]")
        break
    if len(shown) < len(picked):
        why += f"; {len(shown)} fit the budget"
    heading = f"\n\nUser messages since the previous compaction, verbatim: {why}.\n\n"
    return _clip(text + heading + "\n\n".join(shown), budget)


def save_summary(cfg: Config, session: str, summary: str) -> Path:
    """Save a compaction summary as summary-<n>.md and index it; returns its path. Raises OSError."""
    store = SessionStore.from_config(cfg)
    meta = store.meta(session)
    n = int(meta.get("summaries") or 0) + 1
    path = store.path(session, f"summary-{n}.md")
    store.dir(session).mkdir(parents=True, exist_ok=True, mode=0o700)
    write_private(path, summary.rstrip("\n") + "\n")
    meta["summaries"] = n
    store.save_meta(session, meta)
    store.index_add(session, meta, "summary", path)
    return path
