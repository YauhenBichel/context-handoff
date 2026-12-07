"""`context-handoff statusline`: the meter, quietly, in Claude Code's status line.

Claude Code runs a `statusLine` command after each message and passes it the
session as JSON on stdin. This prints one line:

    ctx 152K · turn $0.31 · session $5.20 · note 14:02

context, the last turn's cost and the session's cost at API list prices (from
the transcript, as the meter computes them), and when the session's note was
last saved. With `statusline_command` set (the owner's own statusLine command),
that command gets the same stdin and its first line is shown first, then ours.
It is run without a shell: a command and its arguments.

The plugin never edits settings: the owner points `statusLine` at this command.
Any error prints what it has, and the exit code is always 0.
"""

from __future__ import annotations

import datetime as dt
import json
import shlex
import subprocess

from . import meter
from .adapters.base import Adapter
from .config import Config
from .sessions import SessionStore, epoch

TIMEOUT_S = 2
SEPARATOR = " · "


def ours(event: dict, cfg: Config, adapter: Adapter) -> str:
    parts = []
    transcript = event.get("transcript_path")
    r = None
    if isinstance(transcript, str) and transcript:
        r = meter.measure(adapter.read(transcript), cfg.prices)
    if r is not None:
        parts += [f"ctx {r.context // 1000}K", f"turn ${r.last_turn_usd:.2f}",
                  f"session ${r.session_usd:.2f}"]
    else:
        cost = event.get("cost")
        cost = cost.get("total_cost_usd") if isinstance(cost, dict) else None
        if isinstance(cost, (int, float)):
            parts.append(f"session ${cost:.2f}")
    session = event.get("session_id")
    if isinstance(session, str) and session:
        at = epoch(SessionStore.from_config(cfg).meta(session).get("note_ts"))
        if at is not None:
            parts.append(f"note {dt.datetime.fromtimestamp(at):%H:%M}")
    return SEPARATOR.join(parts)


def theirs(command: str, stdin: str) -> str:
    """The first line the owner's own statusLine command prints, or "" on any problem."""
    try:
        argv = shlex.split(command)
        out = subprocess.run(
            argv, input=stdin, capture_output=True, text=True, timeout=TIMEOUT_S, check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    lines = out.stdout.strip().splitlines()
    return lines[0] if lines else ""


def render(stdin: str, cfg: Config, adapter: Adapter) -> str:
    try:
        event = json.loads(stdin) if stdin.strip() else {}
    except ValueError:
        event = {}
    event = event if isinstance(event, dict) else {}
    line = ours(event, cfg, adapter)
    if cfg.statusline_command:
        first = theirs(cfg.statusline_command, stdin)
        line = " | ".join(p for p in (first, line) if p)
    return line
