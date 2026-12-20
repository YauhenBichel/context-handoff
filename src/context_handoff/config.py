"""Settings: defaults, then ~/.claude/context-handoff.json, then environment.

Config file example (all keys optional):

    {
      "warn_k": 150, "notify_k": 250,
      "warn_turn_usd": 0.50, "warn_session_usd": 20,
      "block_k": 0, "cold_block": false, "prune_days": 30, "session_prune_days": 30,
      "recall_fresh": false, "inject_messages": 5,
      "digest_url": "http://127.0.0.1:11500/v1/chat/completions",
      "prices": {"claude-opus-5-5": [4.0, 20.0, 0.20]}
    }

Environment variables use the same names, upper case, with a
CONTEXT_HANDOFF_ prefix: CONTEXT_HANDOFF_WARN_TURN_USD=1.0 and so on.
A limit set to 0 is turned off.

The notes directory is `handoff_dir`, so its variable is
CONTEXT_HANDOFF_HANDOFF_DIR. The shorter CONTEXT_HANDOFF_DIR, which the
/handoff command named up to 0.1.6, is read too when the first is not set.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

from .prices import DEFAULT_PRICES


def _home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


@dataclass
class Config:
    # Each limit below shows one message, once per session, when it is crossed. 0 turns it off.
    warn_k: int = 150  # context size (thousands of tokens)
    notify_k: int = 250  # a second, higher context size
    warn_turn_usd: float = 0.50  # cost of the last turn
    warn_session_usd: float = 20.0  # whole-session cost
    # Blocks are opt-in: 0 / false (the defaults) never hold a prompt.
    block_k: int = 0  # context size that blocks prompts until `handoff` or `#override`
    block_turn_usd: float = 0.0  # cost of the last turn that blocks prompts
    cold_k: int = 100  # context size from which a long pause is worth a message
    cold_min: int = 60  # minutes without a reply after which the prompt cache has expired
    cold_block: bool = False  # hold the first prompt after a long pause, instead of a message
    statusline_command: str = ""  # an existing statusLine command whose line is shown before ours
    max_age_min: int = 4320  # notes older than this are not resumed
    prune_days: int = 30  # notes older than this are deleted; 0 keeps them all
    session_prune_days: int = 30  # session folders idle longer than this are deleted; 0 keeps them all
    log_max_kb: int = 1024  # meter.jsonl is rotated past this size; 0 never rotates
    # A fresh session (SessionStart "startup") gets the open items of recent sessions in its git root.
    recall_fresh: bool = True  # false turns the recall off
    recall_sessions: int = 2  # how many earlier sessions, newest first
    recall_days: int = 14  # only sessions whose note is younger than this; 0 means any age
    recall_chars: int = 2000  # hard cap on everything the recall adds to the context
    # What the resume note after a compaction or /clear shows (0.4.0). The full note keeps everything.
    inject_messages: int = 5  # the newest owner messages shown verbatim; 0 shows none
    pr_state: bool = True  # look up linked PRs with `gh` (cached, with a timeout) and list only open ones
    scratch_dirs: str = ""  # more throwaway folders, comma-separated, never listed as git roots
    # The local model's "where we are" digest. Off while digest_url is empty; rules are used then.
    digest_url: str = ""  # an OpenAI-compatible chat completions URL, e.g. llm-harness on 127.0.0.1:11500
    digest_model: str = "llm-harness/local"
    digest_timeout_s: int = 10  # the one live try in PreCompact / SessionEnd; the cache is used first
    digest_every_min: int = 15  # the Stop hook refreshes the cache in the background at most this often
    handoff_dir: str = ""
    state_dir: str = ""
    prices: dict = field(default_factory=lambda: dict(DEFAULT_PRICES))

    @property
    def notes(self) -> Path:
        return Path(self.handoff_dir) if self.handoff_dir else _home() / ".claude" / "handoffs"

    @property
    def state(self) -> Path:
        return Path(self.state_dir) if self.state_dir else _home() / ".claude" / "context-handoff"


def _coerce(kind, value):
    if kind is bool or kind == "bool":
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if kind is int or kind == "int":
        return int(float(value))
    if kind is float or kind == "float":
        return float(value)
    return str(value)


def load(path: str | Path | None = None) -> Config:
    cfg = Config()
    path = Path(path) if path else Path(
        os.environ.get("CONTEXT_HANDOFF_CONFIG") or _home() / ".claude" / "context-handoff.json"
    )
    data: dict = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
    for f in fields(Config):
        if f.name == "prices":
            continue
        env = os.environ.get("CONTEXT_HANDOFF_" + f.name.upper())
        if f.name == "handoff_dir" and env in (None, ""):
            env = os.environ.get("CONTEXT_HANDOFF_DIR")
        raw = env if env not in (None, "") else data.get(f.name)
        if raw is not None:
            try:
                setattr(cfg, f.name, _coerce(f.type, raw))
            except (TypeError, ValueError):
                pass
    for prefix, row in (data.get("prices") or {}).items():
        try:
            i, o, r = (float(x) for x in row)
            cfg.prices[prefix] = (i, o, r)
        except (TypeError, ValueError):
            pass
    return cfg
