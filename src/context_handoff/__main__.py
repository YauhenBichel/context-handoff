"""context-handoff entry point.

    context-handoff meter    UserPromptSubmit hook (reads hook JSON on stdin)
    context-handoff resume   SessionStart hook (reads hook JSON on stdin)
    context-handoff end      SessionEnd hook: writes the session note; after /clear, a marker
    context-handoff precompact   PreCompact hook: writes the session note, prints compaction instructions
    context-handoff postcompact  PostCompact hook: saves the compaction summary
    context-handoff stop     Stop hook: keeps the background-task list for the next note
    context-handoff statusline   one status line: context, costs, when the note was saved
    context-handoff report [days]
    context-handoff doctor [settings.json]   the effective auto-compact window per model (read-only)
    context-handoff check <transcript.jsonl>   print what the meter sees
    context-handoff note-path [cwd]   print the path for a new handoff note
    context-handoff digest <session> [transcript]   refresh the local model's "where we are" (the Stop
                 hook starts it in the background when digest_url is set)

Options (before the command):
    --tool NAME   the agent tool whose session files are read (default: claude)

Hooks never fail the session: any error ends with no output and exit 0.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import adapters, config, digest, doctor, meter, notes, report, statusline
from .adapters.base import Adapter
from .handlers import compact as compact_handler
from .handlers import end as end_handler
from .handlers import meter as meter_handler
from .handlers import resume as resume_handler
from .handlers import stop as stop_handler

HOOKS = {
    "meter": meter_handler.run,
    "resume": resume_handler.run,
    "precompact": compact_handler.run,
    "postcompact": compact_handler.post,
    "stop": stop_handler.run,
    "end": end_handler.run,
}


def _hook(handler, adapter: Adapter) -> int:
    try:
        event = json.load(sys.stdin)
        out = handler(event, config.load(), adapter)
    except Exception as exc:  # a hook must never break the session
        print(f"context-handoff: {exc}", file=sys.stderr)
        return 0
    if out:
        print(out if isinstance(out, str) else json.dumps(out))
    return 0


def _report(args: list[str], adapter: Adapter) -> int:
    days = int(args[0]) if args else 7
    print(report.render(config.load(), days, adapter=adapter))
    return 0


def _check(args: list[str], adapter: Adapter) -> int:
    cfg = config.load()
    r = meter.measure(adapter.read(args[0]), cfg.prices)
    if r is None:
        print(f"no {adapter.agent} replies in that transcript")
        return 1
    block, warn = meter.reasons(r, cfg)
    print(r.summary())
    print("block:", "; ".join(block) or "no")
    print("warn: ", "; ".join(warn) or "no")
    return 0


def _note_path(args: list[str]) -> int:
    """For the /handoff command when the hook gave no path: the code names the note, not the agent."""
    print(notes.NoteStore.from_config(config.load()).new_path(args[0] if args else os.getcwd()))
    return 0


def _statusline(adapter: Adapter) -> int:
    try:
        line = statusline.render(sys.stdin.read(), config.load(), adapter)
    except Exception as exc:  # a status line must never show a traceback
        print(f"context-handoff: {exc}", file=sys.stderr)
        return 0
    print(line)
    return 0


def _doctor(args: list[str]) -> int:
    path = Path(args[0]) if args else doctor.default_settings_path()
    print(doctor.render(path, dict(os.environ), config.load()))
    return 0


def _usage() -> int:
    print(__doc__.strip())
    return 2


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    tool = adapters.DEFAULT
    if argv[:1] == ["--tool"]:
        if len(argv) < 2 or argv[1] not in adapters.TOOLS:
            print(f"context-handoff: --tool takes one of: {', '.join(adapters.TOOLS)}", file=sys.stderr)
            return 2
        tool, argv = argv[1], argv[2:]
    adapter = adapters.get(tool)
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd in HOOKS:
        return _hook(HOOKS[cmd], adapter)
    if cmd == "report":
        return _report(args, adapter)
    if cmd == "check" and args:
        return _check(args, adapter)
    if cmd == "doctor":
        return _doctor(args)
    if cmd == "statusline":
        return _statusline(adapter)
    if cmd == "note-path":
        return _note_path(args)
    if cmd == "digest" and args:
        try:
            print(digest.background(config.load(), args[0], args[1] if len(args) > 1 else ""))
        except Exception as exc:  # noqa: BLE001 - a background pass never shows a traceback
            print(f"context-handoff: {exc}", file=sys.stderr)
        return 0
    return _usage()


if __name__ == "__main__":
    sys.exit(main())
