"""Pair a session started by /clear with the session it replaced.

SessionStart(source "clear") gets no predecessor id, so the plugin pairs the two
itself. When the old session ends with reason "clear", SessionEnd leaves a
pending marker `{old_session, anchor, claude_pid, ts}` in `<state>/pending/`.
SessionStart(clear) then looks, in this order, for:

1. the marker of the same Claude Code process: `/clear` happens inside one
   process, so the hook's nearest ancestor named `claude` is the same before and
   after it (checked on Claude Code 2.1.337: the process in
   `~/.claude/sessions/<pid>.json` kept its pid and start time while its session
   id changed through /clear);
2. a `derived-from` record with `via: "clear"` in the new transcript, which
   Claude Code writes, if the transcript exists already;
3. the newest marker with the same anchor written in the last `ANCHOR_WINDOW_S`
   seconds.

A marker is used once and deleted; markers older than a day are deleted too.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable

from .sessions import write_private

PENDING = "pending"
PID_WINDOW_S = 600
ANCHOR_WINDOW_S = 120
STALE_S = 86400
MAX_HOPS = 8
DERIVED_SCAN_LINES = 200


def _ps(pid: int) -> tuple[int, str] | None:
    """(parent pid, command line) of `pid`, or None."""
    try:
        out = subprocess.run(["ps", "-o", "ppid=,command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    parts = out.stdout.strip().split(None, 1)
    if len(parts) < 2 or not parts[0].isdigit():
        return None
    return int(parts[0]), parts[1]


def is_claude(command: str) -> bool:
    """True for the Claude Code process: a native `claude` binary, or node running the npm package."""
    first = command.split()[0] if command.split() else ""
    return os.path.basename(first) == "claude" or "@anthropic-ai/claude-code" in command


def claude_pid(ps: Callable[[int], tuple[int, str] | None] = _ps, start: int | None = None) -> int | None:
    """The pid of the nearest ancestor that is Claude Code, or None."""
    pid = os.getppid() if start is None else start
    for _ in range(MAX_HOPS):
        if pid <= 1:
            return None
        info = ps(pid)
        if info is None:
            return None
        parent, command = info
        if is_claude(command):
            return pid
        pid = parent
    return None


def _folder(root: Path) -> Path:
    return root / PENDING


def write_marker(root: Path, old_session: str, anchor: str, pid: int | None,
                 now: float | None = None) -> Path:
    """Leave the marker for the next SessionStart(clear). Raises OSError."""
    now = time.time() if now is None else now
    folder = _folder(root)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    if pid:
        name = f"pid-{pid}.json"
    else:
        digest = hashlib.sha256(anchor.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        name = f"anchor-{digest}-{now:.0f}.json"
    path = folder / name
    marker = {"old_session": old_session, "anchor": anchor, "claude_pid": pid, "ts": now}
    write_private(path, json.dumps(marker))
    return path


def _markers(root: Path) -> list[tuple[Path, dict]]:
    out = []
    try:
        entries = list(_folder(root).iterdir())
    except OSError:
        return out
    for path in entries:
        if not path.name.endswith(".json") or path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("old_session"), str):
            out.append((path, data))
    return out


def derived_from(transcript: str) -> str:
    """The session a transcript says it was cleared from (`derived-from` record), or ""."""
    try:
        with open(transcript, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i >= DERIVED_SCAN_LINES:
                    break
                if '"derived-from"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                for s in rec.get("sessions") or []:
                    if isinstance(s, dict) and s.get("via") == "clear" and isinstance(s.get("id"), str):
                        return s["id"]
    except OSError:
        pass
    return ""


def take(root: Path, pid: int | None, anchor: str, transcript: str = "",
         now: float | None = None) -> tuple[str, str] | None:
    """(old session, how it was matched) for a session that /clear just started, or None.

    The marker found is deleted, and so are markers older than a day.
    """
    now = time.time() if now is None else now
    markers = _markers(root)
    for path, data in markers:
        if now - float(data.get("ts") or 0) > STALE_S:
            _unlink(path)
    found = None
    if pid:
        found = next(((p, d, "process") for p, d in markers
                      if d.get("claude_pid") == pid and now - float(d.get("ts") or 0) <= PID_WINDOW_S), None)
    if found is None and transcript:
        old = derived_from(transcript)
        if old:
            match = next(((p, d) for p, d in markers if d["old_session"] == old),
                         (None, {"old_session": old}))
            found = (match[0], match[1], "transcript")
    if found is None:
        near = [(float(d.get("ts") or 0), p, d) for p, d in markers
                if d.get("anchor") == anchor and 0 <= now - float(d.get("ts") or 0) <= ANCHOR_WINDOW_S]
        if near:
            _, p, d = max(near, key=lambda t: t[0])
            found = (p, d, "anchor")
    if found is None:
        return None
    path, data, how = found
    if path is not None:
        _unlink(path)
    return data["old_session"], how


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass
