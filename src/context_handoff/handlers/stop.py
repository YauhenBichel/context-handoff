"""Stop: keep Claude Code's own list of background tasks for the next note.

At the end of every turn Claude Code passes `background_tasks` and
`last_assistant_message` to the Stop hook. This handler copies them into the
session's `meta.json`, so a note written later (before a compaction, or when the
session ends) can list the tasks next to the ones read from the transcript,
even when the compaction happens in the middle of a turn.

It replies nothing: it costs no tokens, adds no context, and never makes the
model continue.
"""

from __future__ import annotations

import json

from ..adapters.base import Adapter
from ..config import Config
from ..sessions import SessionStore, now_iso

MAX_TASKS = 50
MAX_TASK_CHARS = 2000
MAX_REPLY_CHARS = 20_000


def _small(item):
    """One task entry as Claude Code gave it, unless it is too big to keep whole."""
    text = json.dumps(item, ensure_ascii=False, default=str)
    return item if len(text) <= MAX_TASK_CHARS else {"truncated": text[:MAX_TASK_CHARS]}


def run(event: dict, cfg: Config, adapter: Adapter | None = None) -> None:
    session = event.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    tasks = event.get("background_tasks")
    tasks = [_small(t) for t in tasks[:MAX_TASKS]] if isinstance(tasks, list) else []
    reply = event.get("last_assistant_message")
    reply = reply[:MAX_REPLY_CHARS] if isinstance(reply, str) else ""
    store = SessionStore.from_config(cfg)
    cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else ""
    meta = store.open(session, cwd)
    meta["stop"] = {"ts": now_iso(), "background_tasks": tasks, "last_assistant_message": reply}
    store.save_meta(session, meta)
    return None
