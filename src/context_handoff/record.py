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
SessionStart hook: the newest messages first, until the budget is used.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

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
INJECT_CHARS = 8000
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


def update(store: SessionStore, session: str, transcript: str) -> dict:
    """The extract state with every complete transcript line read; saved for the next call."""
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
             extra: dict | None = None, git: bool = True) -> dict:
    """What a note holds, as data: the part of the extract state a continuation needs."""
    roots = list(meta.get("roots") or [])
    status = {}
    if git:
        for root in roots[:MAX_GIT_ROOTS]:
            if os.path.isdir(os.path.join(root, ".git")) or os.path.isfile(os.path.join(root, ".git")):
                lines = _git_status(root)
                if lines:
                    status[root] = lines
    running = [dict(t, tool_use_id=k) for k, t in state["tasks"].items() if t.get("status") == "running"]
    return {
        "session": session, "anchor": meta.get("anchor", ""), "roots": roots, "ts": now_iso(),
        "reason": reason, "transcript": state.get("transcript", ""),
        "note": str(store.path(session, NOTE_MD)), "prompts": str(store.path(session, PROMPTS)),
        "folder": str(store.dir(session)),
        "messages": list(state["messages"]), "prs": list(state["prs"].values()),
        "branches": [list(p) for p in state["branches"]], "git_status": status,
        "running": running, "edited": list(state["edited"]), "last_reply": state["last_reply"],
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
    return f"{p.get('repo')}#{p.get('number')} {p.get('url')}"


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
    out += ["## Pull requests linked in this session", ""]
    out += [f"- {_pr_line(p)}" for p in note["prs"]] or ["(none)"]
    out += ["", "## Git roots and branches", ""]
    out += [f"- `{root}` on `{branch}`" for root, branch in note["branches"]] or ["(none)"]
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
    add_roots(meta, state["roots"])
    extra = dict(extra or {})
    stop = meta.get("stop") or {}
    if stop.get("background_tasks"):
        extra.setdefault("stop_tasks", stop["background_tasks"])
    note = snapshot(store, session, meta, state, reason, extra, git)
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


def injection(note: dict, budget: int = INJECT_CHARS) -> str:
    """At most `budget` characters of `note` for a new context: lists first, then messages newest first."""
    head = [
        f"Session note for {note.get('anchor')} (session {note.get('session')}), saved {note.get('ts')} "
        f"({note.get('reason')}).",
        f"Full note: {note.get('note')}",
        f"Every prompt of this session, verbatim: {note.get('prompts')}",
        "Read those files when you need more than what is below.",
    ]
    sections = [
        ("Pull requests linked in this session", [_pr_line(p) for p in note.get("prs", [])]),
        ("Git roots and branches", [f"{r} on {b}" for r, b in note.get("branches", [])]),
        ("Background tasks still running", [_task_line(t) for t in note.get("running", [])]),
    ]
    lines = list(head)
    for title, items in sections:
        if items:
            lines += ["", f"{title}:"] + [f"- {_clip(i, 300)}" for i in items[-20:]]
            if len(items) > 20:
                lines.append(f"- ... {len(items) - 20} earlier ones in the full note")
    text = "\n".join(lines)
    messages = note.get("messages", [])
    if not messages:
        return _clip(text + "\n\nNo user messages since the previous compaction.", budget)
    shown: list[str] = []
    left = budget - len(text) - 200  # room for the heading line below
    for m in reversed(messages):
        entry = f"[{m.get('ts', '')}]\n{m.get('text', '')}"
        if len(entry) + 2 <= left:
            shown.append(entry)
            left -= len(entry) + 2
            continue
        if left > 200:
            shown.append(_clip(entry, left - 60) + "\n[cut here; the full message is in the note]")
        break
    heading = (
        f"\n\nUser messages since the previous compaction, newest first, verbatim "
        f"({len(shown)} of {len(messages)} shown):\n\n"
    )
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
