"""UserPromptSubmit: log the prompt, measure the session, and stay quiet.

On every prompt it first appends the prompt verbatim to the session's prompt log
(`sessions.py`). Then it measures the transcript and keeps the reading in
`meta.json` for the statusline. It adds nothing to the model's context and never
asks the model to do anything or to shape its reply.

It speaks at most once per limit per session: when the context first reaches
`warn_k` or `notify_k`, the last turn first costs `warn_turn_usd` or more, or
the session first passes `warn_session_usd`, one `systemMessage` is shown to
the owner, and only to the owner. After a long pause on a big context (the
prompt cache has expired) it shows the cost of going on, once per pause.

Blocks are opt-in (`block_k`, `block_turn_usd`, `cold_block`); a prompt that
starts with `handoff` or holds `#override` passes them. Background tasks report
through this hook too; they are never blocked and never get a message.

When the owner asks for a handoff note (`handoff ...` or the /handoff command),
the hook gives the model the note's path. That is the only context it adds.
"""

from __future__ import annotations

import datetime as dt
import time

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
    "do not change the name, and do not save copies under other names."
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
    from_owner = not prompt.lstrip().startswith(BACKGROUND)
    store = SessionStore.from_config(cfg)
    if session:
        # First, before anything that reads the transcript: what the owner typed is never lost.
        store.open(session, cwd, path)
        store.log_prompt(session, cwd, prompt, "user" if from_owner else "task")
    where = _owner_asked(cfg, cwd, session, prompt) if meter.asks_for_handoff(prompt) else ""

    r = meter.measure(adapter.read(path), cfg.prices) if path else None
    if r is None:
        return adapter.notice(EVENT, "", where) if where else None
    State(cfg.state, cfg.log_max_kb).log(_record(r, session, cwd))
    meta = store.meta(session) if session else {}
    meta["meter"] = {"ts": _now(), "ctx": r.context, "turn_usd": round(r.last_turn_usd, 4),
                     "session_usd": round(r.session_usd, 4), "model": r.model}

    line, block = _decide(adapter, cfg, r, meta, prompt, from_owner)
    if session:
        store.save_meta(session, meta)
    if block:
        return adapter.block(block)
    if line or where:
        return adapter.notice(EVENT, line, where)
    return None


def _decide(adapter: Adapter, cfg: Config, r: Reading, meta: dict, prompt: str,
            from_owner: bool) -> tuple[str, str]:
    """(message for the owner, block reason); either may be empty. Updates `meta`'s notice marks."""
    if not from_owner:
        return "", ""
    passed = meter.bypassed(prompt)
    idle = meter.cold_for(r, cfg, time.time())
    if idle is not None and cfg.cold_block and not passed:
        return "", _cold(adapter, r, idle) + " Add #override to go on here."
    block, _ = meter.reasons(r, cfg)
    if block and not passed:
        return "", (
            f"[context-handoff] {'; '.join(block)}. {r.summary()}. Every turn re-sends the whole session: "
            "/compact, or start the prompt with handoff for a note. "
            "Add #override to send this prompt anyway."
        )
    said = set(meta.get("noticed") or [])
    parts = []
    if idle is not None and f"cold:{r.last_at}" not in said:
        said.add(f"cold:{r.last_at}")
        parts.append(_cold(adapter, r, idle))
    crossed = [(key, why) for key, why in _limits(r, cfg) if key not in said]
    if crossed:
        said.update(key for key, _ in crossed)
        parts.append(f"[context-handoff] {'; '.join(why for _, why in crossed)}. {r.summary()}.")
    meta["noticed"] = sorted(said)
    return " ".join(parts), ""


def _limits(r: Reading, cfg: Config) -> list[tuple[str, str]]:
    """(mark, reason) for every notice limit the reading is over."""
    out = []
    for k in sorted({cfg.warn_k, cfg.notify_k}):
        if k > 0 and r.context >= k * 1000:
            out.append((f"ctx:{k}", f"context {r.context // 1000}K >= {k}K"))
    if cfg.warn_turn_usd > 0 and r.last_turn_usd >= cfg.warn_turn_usd:
        out.append((f"turn:{cfg.warn_turn_usd:g}",
                    f"last turn ${r.last_turn_usd:.2f} >= ${cfg.warn_turn_usd:.2f}"))
    if cfg.warn_session_usd > 0 and r.session_usd >= cfg.warn_session_usd:
        out.append((f"session:{cfg.warn_session_usd:g}",
                    f"session ${r.session_usd:.2f} >= ${cfg.warn_session_usd:.2f}"))
    return out


def _ago(minutes: float) -> str:
    return f"{minutes:.0f} min" if minutes < 120 else f"{minutes / 60:.0f} h"


def _cold(adapter: Adapter, r: Reading, idle: float) -> str:
    return (
        f"[context-handoff] The last reply was {_ago(idle)} ago, so the prompt cache has expired: this "
        f"prompt writes {r.context // 1000}K tokens again, about ${r.cold_turn_usd:.2f}. For a new task, "
        f"{adapter.clear_command} is cheaper."
    )


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _record(r: Reading, session: str, cwd: str) -> dict:
    return {
        "ts": _now(), "session": session, "cwd": cwd, "model": r.model, "ctx": r.context,
        "turn_usd": round(r.last_turn_usd, 4), "session_usd": round(r.session_usd, 4),
    }


def _where(cfg: Config, cwd: str, session: str) -> str:
    if session:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        target = SessionStore.from_config(cfg).path(session, f"handoff-{stamp}.md")
    else:
        target = notes.NoteStore.from_config(cfg).new_path(cwd)
    return f"{PATH_LINE}{target}\n{PATH_RULES}"


def _owner_asked(cfg: Config, cwd: str, session: str, prompt: str) -> str:
    where = _where(cfg, cwd, session)
    if prompt.lstrip().startswith("/"):
        return where  # the /handoff command brings the instructions itself
    return (
        f"{where}\n\nIf the owner is asking for a handoff note, follow these instructions:\n\n"
        + notes.instructions()
    )
