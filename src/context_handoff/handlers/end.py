"""SessionEnd: a session that ends leaves the same deterministic note as a compaction.

On reason "clear", "logout" or "prompt_input_exit" it writes the session note
(`record.write_note`) and indexes it. On "clear" it also leaves the pending
marker that SessionStart(clear) uses to find this session (`pairing.py`), so the
fresh session gets this note without anyone typing "go".

It replies nothing, and any error is swallowed: a session that is ending must
end.
"""

from __future__ import annotations

from .. import pairing, record
from ..adapters.base import Adapter
from ..config import Config
from ..sessions import SessionStore

REASONS = ("clear", "logout", "prompt_input_exit")


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def run(event: dict, cfg: Config, adapter: Adapter | None = None) -> None:
    session, reason = _text(event.get("session_id")), _text(event.get("reason"))
    if not session or reason not in REASONS:
        return None
    try:
        record.write_note(cfg, session, _text(event.get("cwd")), _text(event.get("transcript_path")),
                          f"session end ({reason})")
    except OSError:
        pass
    if reason == "clear":
        anchor = SessionStore.from_config(cfg).meta(session).get("anchor", "")
        try:
            pairing.write_marker(cfg.state, session, anchor, pairing.claude_pid())
        except OSError:
            pass
    return None
