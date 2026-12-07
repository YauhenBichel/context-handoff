"""`context-handoff doctor`: which auto-compact window is really in effect, per model.

Auto-compaction is the plugin's only automatic handoff, so its trigger point is
what controls cost. Claude Code decides it, per model, in this order:

1. the `CLAUDE_CODE_AUTO_COMPACT_WINDOW` environment variable (the process
   environment, then the `env` block of the settings file);
2. `modelSettings["<model>"].autoCompactWindow`, unless it is "auto";
3. the top-level `autoCompactWindow`;
4. otherwise the model's full context window ("auto").

A per-model "auto" therefore hides the top-level value. A window below 100,000
tokens is not allowed. `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` (1-100) compacts
earlier inside the window.

This only reads and reports. The plugin never edits settings: the owner changes
them by hand.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .config import Config

ENV_WINDOW = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
ENV_PCT = "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"
MIN_WINDOW = 100_000


def parse_window(value) -> int | None:
    """Tokens for 150000, "150000", "150k" or "1m"; None for "auto", empty or anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip().lower().replace("_", "")
        scale = 1
        if text.endswith("k"):
            text, scale = text[:-1], 1000
        elif text.endswith("m"):
            text, scale = text[:-1], 1_000_000
        try:
            number = float(text) * scale
        except ValueError:
            return None
    else:
        return None
    try:
        return int(number)  # NaN and infinity (JSON allows both) are not a window
    except (ValueError, OverflowError):
        return None


def load_settings(path: Path) -> tuple[dict, str]:
    """(settings, problem): the parsed file, or {} and why it could not be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "not found"
    except (OSError, ValueError) as exc:
        return {}, f"cannot be read ({exc})"
    return (data, "") if isinstance(data, dict) else ({}, "is not a JSON object")


AUTO = "auto (full context window)"
SUGGESTED = 150_000


def _is_auto(value) -> bool:
    return isinstance(value, str) and value.strip().lower() == "auto"


def _env_window(settings_env: dict, env: dict) -> tuple[int | None, str, list[str]]:
    """(window, source, warnings) from CLAUDE_CODE_AUTO_COMPACT_WINDOW; the process env wins."""
    raw = env.get(ENV_WINDOW) or settings_env.get(ENV_WINDOW)
    if not raw:
        return None, "", []
    source = f"env {ENV_WINDOW}" + ("" if env.get(ENV_WINDOW) else " (settings env)")
    window = parse_window(raw)
    if window is None:
        return None, "", [f"{ENV_WINDOW}={raw!r} is not a number of tokens"]
    return window, source, []


def _pick(per_model, env_window, env_source, top) -> tuple[str, str]:
    """(window, source) for one model's own value, in Claude Code's order."""
    if env_window is not None:
        return str(env_window), env_source
    own = parse_window(per_model)
    if own is not None:
        return str(own), "modelSettings"
    if _is_auto(per_model):
        return AUTO, 'modelSettings "auto"'
    if top is not None:
        if per_model is not None:
            return str(top), f"top-level (modelSettings value {per_model!r} ignored)"
        return str(top), "top-level autoCompactWindow"
    return AUTO, "default"


def effective(settings: dict, env: dict) -> tuple[list[tuple[str, str, str]], list[str]]:
    """([(model, window, source)], warnings). The first row, model "*", is any model not listed."""
    settings_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    env_window, env_source, warnings = _env_window(settings_env, env)
    top_raw = settings.get("autoCompactWindow")
    top = parse_window(top_raw)
    models = settings.get("modelSettings") if isinstance(settings.get("modelSettings"), dict) else {}

    rows = [("*", *_pick(None, env_window, env_source, top))]
    for model in sorted(models):
        entry = models[model] if isinstance(models[model], dict) else {}
        rows.append((model, *_pick(entry.get("autoCompactWindow"), env_window, env_source, top)))
    hidden = [m for m, _, source in rows if source == 'modelSettings "auto"']
    if hidden and top is not None:
        warnings.append(
            f"top-level autoCompactWindow {top_raw!r} is overridden by \"auto\" for: {', '.join(hidden)}"
        )
    for model, window, _ in rows:
        n = parse_window(window)
        if n is not None and n < MIN_WINDOW:
            warnings.append(f"{model}: window {n} is below the minimum {MIN_WINDOW}")
    pct = env.get(ENV_PCT) or settings_env.get(ENV_PCT)
    if pct:
        warnings.append(f"{ENV_PCT}={pct}: compaction fires at that percentage of the window")
    return rows, warnings


def advice(rows: list[tuple[str, str, str]]) -> list[str]:
    """What the owner should set by hand, from the rows `effective` returned."""
    if rows and rows[0][2].startswith("env "):
        return [f"{ENV_WINDOW} wins over all settings: change or unset it to move the window."]
    lines = []
    for model, window, _ in rows:
        n = parse_window(window)
        if window == AUTO and model == "*":
            lines.append(f'  top level: "autoCompactWindow": {SUGGESTED}')
        elif window == AUTO:
            lines.append(f'  modelSettings["{model}"]: "autoCompactWindow": {SUGGESTED}')
        elif n is not None and n < MIN_WINDOW:
            where = "top level" if model == "*" else f'modelSettings["{model}"]'
            lines.append(f'  {where}: "autoCompactWindow": {MIN_WINDOW} or more')
    if not lines:
        return ["Nothing to change: every model compacts at a set window."]
    return [
        "To compact before the full context window, set by hand in settings.json:",
        *lines,
        f"  or export {ENV_WINDOW}={SUGGESTED} (it wins over all settings). The minimum is {MIN_WINDOW}.",
    ]


def render(settings_path: Path, env: dict, cfg: Config) -> str:
    settings, problem = load_settings(settings_path)
    out = [f"settings: {settings_path}" + (f" ({problem})" if problem else "")]
    rows, warnings = effective(settings, env)
    names = ["(any other)" if m == "*" else m for m, _, _ in rows]
    width = max(len(n) for n in names + ["model"])
    out.append("")
    out.append(f"{'model':<{width}}  effective auto-compact window, and where it comes from")
    for name, (_, window, source) in zip(names, rows):
        out.append(f"{name:<{width}}  {window}  [{source}]")
    if warnings:
        out += ["", "warnings:"] + [f"  - {w}" for w in warnings]
    out += ["", "plugin (~/.claude/context-handoff.json and CONTEXT_HANDOFF_*):"]
    out.append(f"  notices at {cfg.warn_k}K and {cfg.notify_k}K context, ${cfg.warn_turn_usd:.2f} a turn, "
               f"${cfg.warn_session_usd:.2f} a session (0 = off)")
    blocks = []
    if cfg.block_k > 0:
        blocks.append(f"block_k {cfg.block_k}K")
    if cfg.block_turn_usd > 0:
        blocks.append(f"block_turn_usd ${cfg.block_turn_usd:.2f}")
    if cfg.cold_block:
        blocks.append("cold_block")
    out.append("  blocks: " + (", ".join(blocks) + " (opt-in, on)" if blocks else "none"))
    out.append(f"  state: {cfg.state}")
    out += ["", "The plugin never edits settings.", *advice(rows)]
    return "\n".join(out)


def default_settings_path() -> Path:
    return Path(os.environ.get("HOME") or Path.home()) / ".claude" / "settings.json"
