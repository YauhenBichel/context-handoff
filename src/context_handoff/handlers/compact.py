"""PreCompact and PostCompact hooks: compaction is the handoff, and it loses nothing on disk.

PreCompact first writes the deterministic session note (`record.write_note`):
every message the owner typed since the last compaction, verbatim, the pull
requests, branches, running background tasks and edited files, all read from the
transcript by Python. Then it prints the compaction instructions: Claude Code
appends a PreCompact hook's stdout to them, so the summary is shaped like a
handoff note, and it is told where the verbatim record is.

PostCompact saves the summary the model wrote (`compact_summary`) next to the
note, as `summary-<n>.md`.

After an automatic compaction the session continues by itself; SessionStart
(source "compact") puts the newest part of the note back into the context.
Neither hook ever blocks: on any error the instructions are still printed, and
the summary is simply not saved.
"""

from __future__ import annotations

from .. import record
from ..adapters.base import Adapter
from ..config import Config

INSTRUCTIONS = """\
Write the summary as a handoff note that lets the session continue with no other context:
- Goal: what the owner asked for, in one or two lines.
- State: what is done and verified, what is half-done, what is unverified.
- Decisions made, with the reason, so they are not re-litigated.
- Open items and next steps, in order, the very next step first.
- Where things are: exact branches, PR numbers, file paths, services, commands to re-check state.
- Gotchas found in this session.
Keep exact names, paths and numbers. Leave out code dumps and logs; point to files instead.
Hard limit: about 8 KB (roughly 1,200 words). Drop finished and merged work first; keep what is still open.
Do not copy the owner's messages or the PR and branch lists: the session note named below has them verbatim.
Do not include secrets, keys, tokens or personal data."""


SAVED = (
    "The verbatim user messages and the open work (pull requests, branches, running background tasks, "
    "edited files) are saved in {path}; do not paraphrase away any user requirement."
)


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def run(event: dict, cfg: Config, adapter: Adapter | None = None) -> str:
    """Plain text: Claude Code appends a PreCompact hook's stdout to its compaction instructions."""
    session = _text(event.get("session_id"))
    if not session:
        return INSTRUCTIONS
    trigger = _text(event.get("trigger")) or "auto"
    extra = {}
    if trigger == "manual" and _text(event.get("custom_instructions")).strip():
        extra["custom_instructions"] = _text(event.get("custom_instructions"))
    try:
        path = record.write_note(
            cfg, session, _text(event.get("cwd")), _text(event.get("transcript_path")),
            f"before {trigger} compaction", extra,
        )
    except Exception:  # the instructions matter more than the note: never lose them
        return INSTRUCTIONS
    return f"{INSTRUCTIONS}\n{SAVED.format(path=path)}"


def post(event: dict, cfg: Config, adapter: Adapter | None = None) -> None:
    """PostCompact: keep the model's summary on disk. No reply: this hook has no decision to make."""
    session, summary = _text(event.get("session_id")), _text(event.get("compact_summary"))
    if session and summary.strip():
        try:
            record.save_summary(cfg, session, summary)
        except OSError:
            pass
    return None
