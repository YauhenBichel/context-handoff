"""What matters right now: the judgement behind the resume note (0.4.0).

The extract state (`record.py`) keeps everything the transcript says. This
module decides what of it a continuation needs next turn, from real signals,
and says in one line what it left out:

  * **Git roots and branches.** Scratch folders (`/tmp`, `/private/tmp`, a
    Claude scratchpad, the plugin's own folders) and detached `HEAD` entries are
    never open work. A branch that no longer exists was merged or dropped. A
    default branch (`main`, `master`, ...) the session never edited in, with a
    clean tree, was only read. What is left is ordered by whether the session
    edited files there.
  * **Pull requests.** One `gh pr list --state all` per repository, cached for
    `PR_TTL_S`, with a timeout, gives the state, draft flag and CI of every
    linked PR. Only open ones are listed; merged and closed ones are counted.
    Offline, the cache (any age) is used, else the newest few are listed with
    "state unknown".
  * **Owner messages.** The newest `inject_messages` (5), verbatim. A short
    reply ("ok", "merged") carries the end of the reply it answered, so it makes
    sense alone. When all of those are short, the newest substantial message,
    usually the task in progress, takes the oldest slot.

Everything here runs in PreCompact or SessionEnd (git and gh) or is pure
(message choice at SessionStart); the per-prompt hook never calls it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from .config import Config
from .sessions import write_private

PR_TTL_S = 300
GH_TIMEOUT_S = 6
GH_DEADLINE_S = 12
GH_REPOS = 4
GH_LIMIT = 200
UNKNOWN_SHOWN = 3
GIT_TIMEOUT_S = 2
DEFAULT_BRANCHES = ("main", "master", "trunk", "develop")
SHORT_MESSAGE = 80
REPLY_CONTEXT = 200
PR_CACHE = "pr-state.json"
_SCRATCHPAD = re.compile(r"/claude-\d+/")
_FAILED = ("FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "ERROR", "STARTUP_FAILURE")


# --- roots and branches -------------------------------------------------------------------------------


TEMP_DIRS = ("/tmp", "/private/tmp", "/var/tmp")  # tests clear it: their repos live in temp dirs


def scratch_prefixes(cfg: Config) -> list[str]:
    home = os.environ.get("HOME") or str(Path.home())
    base = [*TEMP_DIRS, str(cfg.notes), str(cfg.state),
            os.path.join(home, ".claude", "handoffs"), os.path.join(home, ".claude", "projects")]
    extra = [p.strip() for p in (cfg.scratch_dirs or "").split(",") if p.strip()]
    return [os.path.normpath(os.path.expanduser(p)) for p in base + extra]


def is_scratch(path: str, cfg: Config) -> bool:
    """True for a throwaway folder: temp dirs, a Claude scratchpad, the plugin's own folders."""
    if not path:
        return True
    norm = os.path.normpath(path)
    if _SCRATCHPAD.search(norm + "/"):
        return True
    return any(norm == p or norm.startswith(p.rstrip("/") + "/") for p in scratch_prefixes(cfg))


def _git(root: str, *args: str) -> list[str] | None:
    try:
        out = subprocess.run(["git", "-C", root, "--no-optional-locks", *args], capture_output=True,
                             text=True, timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.splitlines() if out.returncode == 0 else None


def local_branches(root: str) -> set[str] | None:
    lines = _git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return None if lines is None else {ln.strip() for ln in lines if ln.strip()}


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def pick_branches(cfg: Config, branches: list, edited: list[str], status: dict[str, list[str]],
                  git: bool = True, existing=local_branches) -> tuple[list[list[str]], dict[str, int]]:
    """(branches worth showing, counts of the hidden ones by reason)."""
    hidden = {"scratch": 0, "detached": 0, "gone": 0, "only read": 0}
    kept: list[tuple[int, int, list[str]]] = []
    known: dict[str, set[str] | None] = {}
    for i, pair in enumerate(branches):
        if not (isinstance(pair, (list, tuple)) and len(pair) == 2):
            continue
        root, branch = str(pair[0]), str(pair[1])
        if is_scratch(root, cfg):
            hidden["scratch"] += 1
            continue
        if branch == "HEAD":
            hidden["detached"] += 1
            continue
        touched = any(_under(p, root) for p in edited)
        if git and os.path.exists(os.path.join(root, ".git")):
            if root not in known:
                known[root] = existing(root)
            if known[root] is not None and branch not in known[root]:
                hidden["gone"] += 1
                continue
            dirty = any(not ln.startswith("##") for ln in status.get(root, []))
            if branch in DEFAULT_BRANCHES and not touched and not dirty:
                hidden["only read"] += 1
                continue
        kept.append((0 if touched else 1, -i, [root, branch]))
    kept.sort()
    return [p for _, _, p in kept], {k: v for k, v in hidden.items() if v}


def hidden_line(what: str, shown: int, hidden: dict[str, int]) -> str:
    """One line for the reader: '3 open PRs (12 merged, 1 closed hidden)'."""
    rest = ", ".join(f"{n} {why}" for why, n in hidden.items() if n)
    return f"{shown} {what}" + (f" ({rest} hidden)" if rest else "")


# --- pull requests ------------------------------------------------------------------------------------


def _run_gh(repo: str, timeout: float) -> list[dict] | None:
    """Every PR of `repo` (newest GH_LIMIT) with state, draft flag and CI; None when gh fails."""
    try:
        out = subprocess.run(
            ["gh", "pr", "list", "--repo", repo, "--state", "all", "--limit", str(GH_LIMIT),
             "--json", "number,state,isDraft,statusCheckRollup"],
            capture_output=True, text=True, timeout=timeout, check=False,
            env={**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        data = json.loads(out.stdout)
    except ValueError:
        return None
    return data if isinstance(data, list) else None


GH_RUNNER = _run_gh  # tests replace this; nothing else calls gh


def ci_of(rollup) -> str:
    if not isinstance(rollup, list) or not rollup:
        return "no CI"
    states = [str(c.get("conclusion") or c.get("state") or "").upper() for c in rollup if isinstance(c, dict)]
    pending = [c for c in rollup if isinstance(c, dict)
               and (str(c.get("status") or "COMPLETED").upper() != "COMPLETED"
                    or str(c.get("state") or "").upper() in ("PENDING", "EXPECTED"))]
    if any(s in _FAILED for s in states):
        return "CI failing"
    if pending:
        return "CI running"
    return "CI passing"


def _load_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _refresh(cfg: Config, cache: dict, repos: list[str], now: float) -> bool:
    """Ask gh about the repositories whose cache entry is old; True when the cache changed."""
    deadline = time.monotonic() + GH_DEADLINE_S
    changed = False
    for repo in repos[:GH_REPOS]:
        entry = cache.get(repo) if isinstance(cache.get(repo), dict) else {}
        left = deadline - time.monotonic()
        if now - float(entry.get("ts") or 0) < PR_TTL_S or left <= 0.5:
            continue
        rows = GH_RUNNER(repo, min(GH_TIMEOUT_S, left))
        if rows is None:
            continue
        cache[repo] = {"ts": now, "prs": {
            str(r.get("number")): {"state": str(r.get("state") or "").upper(), "draft": bool(r.get("isDraft")),
                                   "ci": ci_of(r.get("statusCheckRollup"))}
            for r in rows if isinstance(r, dict) and r.get("number") is not None}}
        changed = True
    return changed


def pr_states(cfg: Config, prs: list[dict], now: float | None = None) -> dict[str, dict]:
    """url -> {"state": OPEN|MERGED|CLOSED|unknown, "draft": bool, "ci": str, "stale": bool}."""
    now = time.time() if now is None else now
    path = cfg.state / PR_CACHE
    cache = _load_cache(path)
    by_repo: dict[str, list[dict]] = {}
    for p in prs:
        if p.get("repo") and p.get("number") is not None:
            by_repo.setdefault(str(p["repo"]), []).append(p)
    # the repositories linked most recently first; older ones only from the cache
    order = sorted(by_repo, key=lambda r: max(str(p.get("ts") or "") for p in by_repo[r]), reverse=True)
    if cfg.pr_state and _refresh(cfg, cache, order, now):
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_private(path, json.dumps(cache))
        except OSError:
            pass
    unknown = {"state": "unknown", "draft": False, "ci": "", "stale": True}
    out: dict[str, dict] = {}
    for repo, items in by_repo.items():
        entry = cache.get(repo) if isinstance(cache.get(repo), dict) else {}
        fresh = now - float(entry.get("ts") or 0) < PR_TTL_S
        rows = entry.get("prs") if isinstance(entry.get("prs"), dict) else {}
        for p in items:
            row = rows.get(str(p.get("number")))
            out[str(p.get("url"))] = dict(row, stale=not fresh) if isinstance(row, dict) else dict(unknown)
    return out


def pick_prs(prs: list[dict], states: dict[str, dict]) -> tuple[list[dict], dict[str, int]]:
    """(open PRs with their state, newest first; counts of hidden ones). Unknown: only the newest few."""
    shown: list[dict] = []
    hidden = {"merged": 0, "closed": 0, "state unknown": 0}
    unknown = 0
    for p in sorted(prs, key=lambda p: str(p.get("ts") or ""), reverse=True):
        st = states.get(str(p.get("url"))) or {"state": "unknown"}
        state = st.get("state")
        if state == "MERGED":
            hidden["merged"] += 1
        elif state == "CLOSED":
            hidden["closed"] += 1
        elif state == "OPEN":
            shown.append(dict(p, **{k: st.get(k) for k in ("state", "draft", "ci", "stale")}))
        elif unknown < UNKNOWN_SHOWN:
            unknown += 1
            shown.append(dict(p, state="unknown"))
        else:
            hidden["state unknown"] += 1
    return shown, {k: v for k, v in hidden.items() if v}


def pr_text(p: dict) -> str:
    """'owner/repo#12 (open, CI failing) https://...'."""
    state = p.get("state")
    if state == "OPEN":
        bits = ["draft" if p.get("draft") else "open"] + [str(p["ci"])] * bool(p.get("ci"))
        bits += ["cached"] * bool(p.get("stale"))
    elif state:
        bits = ["state unknown" if state == "unknown" else str(state).lower()]
    else:
        bits = []
    label = f" ({', '.join(bits)})" if bits else ""
    return f"{p.get('repo')}#{p.get('number')}{label} {p.get('url')}"


# --- owner messages -----------------------------------------------------------------------------------


def substantial(text: str) -> bool:
    t = (text or "").strip()
    return len(t) >= SHORT_MESSAGE or "\n" in t


def reply_context(last_reply: str) -> str:
    """The end of the reply a short message answers: its last REPLY_CONTEXT characters, on one line."""
    flat = " ".join((last_reply or "").split())
    return flat if len(flat) <= REPLY_CONTEXT else "…" + flat[-(REPLY_CONTEXT - 1):]


def pick_messages(messages: list[dict], cap: int) -> tuple[list[dict], str]:
    """(messages to show, newest first, each verbatim; one line saying what was picked)."""
    if cap <= 0 or not messages:
        return [], ""
    deduped: list[dict] = []
    for m in messages:
        if deduped and deduped[-1].get("text") == m.get("text"):
            continue
        deduped.append(m)
    picked = list(reversed(deduped[-cap:]))
    kept_task = False
    if not any(substantial(m.get("text", "")) for m in picked):
        older = [m for m in deduped[:-cap] if substantial(m.get("text", ""))]
        if older:
            picked = picked[:-1] + [dict(older[-1], task=True)] if len(picked) >= cap else \
                picked + [dict(older[-1], task=True)]
            kept_task = True
    why = f"{len(picked)} of {len(messages)} owner messages, newest first"
    extra = []
    if kept_task:
        extra.append("the newest longer one kept as the task in progress")
    if len(messages) - len(picked) > 0:
        extra.append(f"{len(messages) - len(picked)} older ones in the full note")
    return picked, why + (f" ({'; '.join(extra)})" if extra else "")


__all__ = ["GH_RUNNER", "ci_of", "hidden_line", "is_scratch", "pick_branches", "pick_messages", "pick_prs",
           "pr_states", "pr_text", "reply_context", "substantial"]
