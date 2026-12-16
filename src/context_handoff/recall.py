"""The open items of recent sessions in a git root, for a fresh session (0.3.0).

A new window in a repository used to get one line about an unfinished note and
nothing else. `open_items()` collects what the last few sessions there left
open, from files the plugin already wrote, newest session first:

  * the pull requests each session linked, its git roots and branches, and the
    background tasks that were running when its note was saved (`note.json`)
  * the "Open items and next steps" (or "Pending tasks") part of its newest
    compaction summary (`summary-<n>.md`), and nothing else of the summary

It never reads a transcript, the prompt log's text is used only to recognise
and drop a summary line that repeats a prompt, and the note's verbatim
messages, last reply, git status and edited files are left out: the prompts are
the largest and most private part, and tool output can hold file contents.
Lines that look like credentials are dropped too.

The result is plain text, cut by whole lines to the caller's budget. Every
read is best effort: a missing or corrupt file leaves that part out.
"""

from __future__ import annotations

import re
import time

from .config import Config
from .sessions import SessionStore, epoch, git_root

ITEM_CHARS = 240  # one PR, branch, task or open-item line
LIST_ITEMS = 8  # per list and session
SUMMARY_MAX_BYTES = 200_000  # a summary is a few KB; anything bigger is not read
QUOTE_MIN = 20  # a quoted span this long that is part of a prompt drops its line

_OPEN_HEADING = re.compile(r"open items|pending tasks", re.IGNORECASE)
# A section heading in a model-written summary: "## Open items", "**State**:", "4. Pending Tasks:",
# "Decisions made:". List items ("- ...", "* ...") are never headings.
_HEADING = re.compile(
    r"^\s{0,3}(?:#{1,6}\s+\S|\d{1,2}[.)]\s+(?:\*\*)?[A-Z][^:]{0,80}:?\s*(?:\*\*)?:?\s*$|\*\*[^*]{1,80}\*\*:?\s*$"
    r"|[A-Z][A-Za-z ,/&'()-]{0,60}:\s*$)"
)
_SECRET = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|AKIA[0-9A-Z]{16}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY|eyJ[A-Za-z0-9_-]{10,}\.eyJ"
    r"|(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S{6,})",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"\"([^\"]+)\"|“([^”]+)”|'([^']+)'|`([^`]+)`")


def _plain(text: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", "?", str(text))


def _clip(text: str, limit: int = ITEM_CHARS) -> str:
    text = _plain(text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _norm(text: str) -> str:
    return " ".join(str(text).split()).lower()


def recent_sessions(store: SessionStore, root: str, count: int, since: float, exclude: str = "") -> list[dict]:
    """The newest `note` index record of each of the last `count` sessions whose anchor or roots hold `root`."""
    latest: dict[str, tuple[float, dict]] = {}
    for rec in store.index():
        session, at = rec.get("session"), epoch(rec.get("ts"))
        if rec.get("kind") != "note" or not isinstance(session, str) or not session or session == exclude:
            continue
        if at is None or at < since:
            continue
        roots = rec.get("roots") if isinstance(rec.get("roots"), list) else []
        if root not in [rec.get("anchor")] + roots:
            continue
        if session not in latest or at >= latest[session][0]:
            latest[session] = (at, rec)
    newest = sorted(latest.values(), key=lambda t: t[0], reverse=True)
    return [rec for _, rec in newest[: max(0, count)]]


def _newest_summary(store: SessionStore, session: str) -> str:
    folder = store.dir(session)
    try:
        paths = [p for p in folder.glob("summary-*.md") if re.fullmatch(r"summary-\d+\.md", p.name)]
    except OSError:
        return ""
    paths.sort(key=lambda p: int(p.stem.split("-")[1]), reverse=True)
    for path in paths:
        try:
            if path.stat().st_size > SUMMARY_MAX_BYTES:
                continue
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return ""


def open_section(summary: str) -> list[str]:
    """The lines under the summary's "Open items ..." or "Pending tasks" heading, up to the next heading."""
    lines = summary.splitlines()
    for i, line in enumerate(lines):
        if _HEADING.match(line) and _OPEN_HEADING.search(line):
            body = []
            for nxt in lines[i + 1:]:
                if _HEADING.match(nxt):
                    break
                if nxt.strip():
                    body.append(nxt.rstrip())
            return body
    return []


def _prompts(store: SessionStore, session: str, note: dict) -> list[str]:
    """The owner's prompts of `session`, normalised: the prompt log and the note's own messages."""
    texts = [rec.get("prompt") for rec in store.prompts(session)]
    messages = note.get("messages") if isinstance(note.get("messages"), list) else []
    texts += [m.get("text") for m in messages if isinstance(m, dict)]
    return list({_norm(t) for t in texts if isinstance(t, str) and len(t.strip()) >= QUOTE_MIN})


def _repeats_prompt(line: str, prompts: list[str]) -> bool:
    """True when `line` is, contains, or quotes part of one of the owner's prompts."""
    if not prompts:
        return False
    whole = _norm(re.sub(r"^\s*(?:[-*>]|\d+[.)])\s*", "", line)).strip("\"'“”` ")
    spans = [whole] + [_norm(next(g for g in m.groups() if g)) for m in _QUOTED.finditer(line)]
    for prompt in prompts:
        if prompt in _norm(line):
            return True
        for span in spans:
            if len(span) >= QUOTE_MIN and span in prompt:
                return True
    return False


def _safe(line: str) -> bool:
    return not _SECRET.search(line)


def session_block(store: SessionStore, rec: dict, note: dict, now: float) -> list[str]:
    """The lines for one session: a heading, then whatever it left open. [] when nothing is open."""
    def items(values) -> list:
        return values[-LIST_ITEMS:] if isinstance(values, list) else []

    if isinstance(note.get("prs_open"), list):  # 0.4.0 notes: merged and closed PRs are not open items
        prs = [p for p in items(note["prs_open"]) if isinstance(p, dict)]
    else:
        prs = [p for p in items(note.get("prs")) if isinstance(p, dict)]
    branches = [b for b in items(note.get("branches")) if isinstance(b, list) and len(b) == 2]
    running = [t for t in items(note.get("running")) if isinstance(t, dict)]
    session = str(rec.get("session"))
    prompts = _prompts(store, session, note)
    open_lines = [
        ln for ln in open_section(_newest_summary(store, session))
        if _safe(ln) and not _repeats_prompt(ln, prompts)
    ][: LIST_ITEMS * 2]

    out: list[str] = []
    if prs:
        out.append("Pull requests linked:")
        out += ["- " + _clip(f"{p.get('repo')}#{p.get('number')} {p.get('url')}") for p in prs]
    if branches:
        out.append("Branches:")
        out += ["- " + _clip(f"{b[0]} on {b[1]}") for b in branches]
    if running:
        out.append("Background tasks running when the note was saved:")
        for t in running:
            line = f"[{t.get('tool')}] {t.get('description') or '(no description)'}"
            if t.get("task_id"):
                line += f"; task id {t['task_id']}"
            if _safe(line):
                out.append(f"- {_clip(line)}")
    if open_lines:
        out.append("Open items and next steps (from its last compaction summary):")
        out += [_clip(ln) for ln in open_lines]
    if not out:
        return []
    at = epoch(note.get("ts")) or epoch(rec.get("ts")) or now
    hours = max(0.0, now - at) / 3600
    ago = f"{hours * 60:.0f} min" if hours < 2 else (f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} d")
    head = f"Session {session[:8]}, note saved {ago} ago ({_clip(note.get('reason') or 'unknown', 60)}):"
    return [head] + out + [f"Full note: {_clip(note.get('note') or store.dir(session) / 'note.md', 300)}"]


def fit(lines: list[str], budget: int) -> str:
    """`lines` joined, cut by whole lines to at most `budget` characters, with a mark where it was cut."""
    mark = "[cut to the recall budget; the full notes have the rest]"
    out: list[str] = []
    used = 0
    for i, line in enumerate(lines):
        cost = len(line) + (1 if out else 0)
        rest = i + 1 < len(lines)
        reserve = len(mark) + 1 if rest else 0
        if used + cost + reserve > budget:
            if out and used + len(mark) + 1 <= budget:
                out.append(mark)
            break
        out.append(line)
        used += cost
    return "\n".join(out)


def open_items(cfg: Config, cwd: str, exclude: str, budget: int, load_note) -> tuple[str, int]:
    """(text, sessions shown) for `cwd`'s git root; ("", 0) outside a repository or with nothing open."""
    root = git_root(cwd)
    if not root or budget <= 0 or cfg.recall_sessions <= 0:
        return "", 0
    store = SessionStore.from_config(cfg)
    now = time.time()
    since = now - cfg.recall_days * 86400 if cfg.recall_days > 0 else 0.0
    lines: list[str] = []
    heads: set[str] = set()
    for rec in recent_sessions(store, root, cfg.recall_sessions, since, exclude):
        note = load_note(cfg, str(rec.get("session")))
        if not isinstance(note, dict):
            continue
        block = session_block(store, rec, note, now)
        if block:
            lines += ([""] if lines else []) + block
            heads.add(block[0])
    text = fit(lines, budget)
    shown = sum(1 for line in text.split("\n") if line in heads)  # a session the cut left out is not counted
    return (text, shown) if shown else ("", 0)


__all__ = ["fit", "open_items", "open_section", "recent_sessions", "session_block"]
