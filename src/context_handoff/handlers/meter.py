"""UserPromptSubmit: warn, ask for a handoff note, or block, when a session gets expensive.

Over a warn limit it asks the agent to write a handoff note when the current
task is done, and to update it each time the context has grown by `refresh_k`.
Over a block limit it blocks the prompt until the owner asks for the handoff
(prompt starts with "handoff") or overrides it ("#override").

It also blocks the first prompt after a long pause on a big context. The prompt
cache has expired by then, so that prompt would pay to write the whole context
again. Writing a note at that point costs the same, which is why the note is
asked for earlier, from `cold_k` on: it is ready before the pause.

Claude Code also runs this hook when a background task reports back. Nobody may
be there to answer a block, so those prompts are never blocked.

Whenever a note is asked for, by the meter or by the owner (`handoff ...` or the
/handoff command), this hook computes the note's full path and gives it to the
agent. The agent never builds the file name, the project or the time itself.
"""

from __future__ import annotations

import datetime as dt
import time
from pathlib import Path

from .. import adapters, meter, notes
from ..adapters.base import Adapter
from ..config import Config
from ..meter import Reading
from ..sessions import SessionStore
from ..state import State

EVENT = "UserPromptSubmit"
# commands/handoff.md tells the agent to look for this line.
PATH_LINE = "[context-handoff] Handoff note path: "
PATH_RULES = (
    "Save the handoff note to exactly this path, creating the folder if needed. Write one file only: "
    "do not change the name, the project or the time in it, and do not save copies under other names."
)

UPDATE_RULE = (
    "This session already saved a note there: replace its text so it describes the state now."
)
BACKGROUND = "<task-notification"


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def run(event: dict, cfg: Config, adapter: Adapter | None = None) -> dict | None:
    """Hook reply as a dict, or None for no reply."""
    adapter = adapter or adapters.get()
    path = _text(event.get("transcript_path"))
    session = _text(event.get("session_id"))
    cwd = _text(event.get("cwd"))
    prompt = _text(event.get("prompt"))
    if session:
        # First, before anything that reads the transcript: what the owner typed is never lost.
        store = SessionStore.from_config(cfg)
        store.open(session, cwd, path)
        store.log_prompt(session, cwd, prompt, "task" if prompt.lstrip().startswith(BACKGROUND) else "user")
    # The owner asks for the note: say where it goes, metered session or not.
    where = _owner_asked(cfg, cwd, session, prompt) if meter.asks_for_handoff(prompt) else ""
    only_where = adapter.notice(EVENT, "", where) if where else None

    if not path or not Path(path).is_file():
        return only_where
    r = meter.measure(adapter.read(path), cfg.prices)
    if r is None:
        return only_where

    state = State(cfg.state, cfg.log_max_kb)
    state.log(_record(r, session, cwd))

    now = time.time()
    block, warn = meter.reasons(r, cfg)
    idle = meter.cold_for(r, cfg, now)
    if meter.bypassed(prompt):
        if block or warn or idle is not None:
            return adapter.notice(EVENT, f"[context-handoff] {r.summary()}; prompt let through.", where)
        return only_where
    from_owner = not prompt.lstrip().startswith(BACKGROUND)
    if idle is not None and from_owner:
        return adapter.block(_cold(adapter, cfg, cwd, session, r, idle, now))
    if block and from_owner:
        return adapter.block(
            f"[context-handoff] {'; '.join(block)}. {r.summary()}. Every turn re-sends the whole "
            f"session. Type: handoff ({adapter.agent} saves a note), then {adapter.clear_command} and "
            "type go. Add #override to send this prompt anyway."
        )
    early = meter.worth_a_note(r, cfg)
    if not warn and not early:
        return None
    if cfg.auto_handoff and session and state.note_due(session, r.context, cfg.refresh_k * 1000):
        why = warn or [f"context {r.context // 1000}K >= {cfg.cold_k}K, worth a note before a long pause"]
        return _ask_for_note(adapter, cfg, cwd, session, r, why)
    if not warn:
        return None
    return adapter.notice(
        EVENT,
        f"[context-handoff] {r.summary()}. Finish this task, type handoff, then "
        f"{adapter.clear_command} and go.",
    )


def _ago(minutes: float) -> str:
    return f"{minutes:.0f} min" if minutes < 120 else f"{minutes / 60:.0f} h"


def _cold(adapter: Adapter, cfg: Config, cwd: str, session: str, r: Reading, idle: float, now: float) -> str:
    start = (
        f"[context-handoff] The last reply was {_ago(idle)} ago, so the prompt cache has expired. Going on "
        f"here writes {r.context // 1000}K tokens again, about ${r.cold_turn_usd:.2f}. "
    )
    note = notes.NoteStore.from_config(cfg).ready(cwd, session)
    try:
        age = (now - note.stat().st_mtime) / 60 if note else None
    except OSError:
        age = None
    if age is None:
        return start + (
            f"This session has no unused handoff note. For a new task, type {adapter.clear_command}. To go on "
            "here, add #override to the prompt, or type handoff to save a note first."
        )
    return start + (
        f"A handoff note from {_ago(age)} ago is ready: type {adapter.clear_command}, then go. Work done "
        "after the note is not in it. Add #override to go on here anyway."
    )


def _record(r: Reading, session: str, cwd: str) -> dict:
    return {
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "session": session, "cwd": cwd, "model": r.model, "ctx": r.context,
        "turn_usd": round(r.last_turn_usd, 4), "session_usd": round(r.session_usd, 4),
    }


def _where(cfg: Config, cwd: str, session: str) -> str:
    store = notes.NoteStore.from_config(cfg)
    # One unused note per session: an older copy left behind would be loaded by a later fresh start.
    earlier = store.ready(cwd, session)
    if earlier:
        return f"{PATH_LINE}{earlier}\n{PATH_RULES} {UPDATE_RULE}"
    return f"{PATH_LINE}{store.new_path(cwd, session=session)}\n{PATH_RULES}"


def _owner_asked(cfg: Config, cwd: str, session: str, prompt: str) -> str:
    where = _where(cfg, cwd, session)
    if prompt.lstrip().startswith("/"):
        return where  # the /handoff command brings the instructions itself
    return (
        f"{where}\n\nIf the owner is asking for a handoff note, follow these instructions:\n\n"
        + notes.instructions()
    )


def _ask_for_note(adapter: Adapter, cfg: Config, cwd: str, session: str, r: Reading, warn: list[str]) -> dict:
    context = (
        f"[context-handoff] This session has become expensive: {'; '.join(warn)}. {r.summary()}. "
        "Answer the owner's message first. Then, at the end of the current task (or now, if "
        "nothing is in progress), write a handoff note.\n\n"
        f"{_where(cfg, cwd, session)}\n\nFollow these instructions:\n\n" + notes.instructions()
    )
    return adapter.notice(
        EVENT,
        f"[context-handoff] {r.summary()}. {adapter.agent} will write a handoff note after this "
        f"task; then {adapter.clear_command} and type go.",
        context,
    )
