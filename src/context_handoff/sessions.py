"""Per-session storage, keyed by session id and anchored to a git root.

Everything a session leaves behind lives in one folder,
`<state>/sessions/<session id>/`:

    meta.json      anchor, every git root the session touched, small state
    prompts.jsonl  every prompt the owner typed, verbatim, append-only

Later releases add the deterministic note and the compaction summaries there.

The **anchor** is the git toplevel of the working directory at the session's
first hook call (the directory itself outside a repository). It is stored once
and never computed again, so a session that moves between folders (`cd` into
another repository, a scratchpad, a sibling project) keeps its notes in one
place. Every root it touches is recorded too.

`<state>/index.jsonl` is append-only, one record per saved artefact:
`{session, anchor, roots, ts, kind, path}`. A lookup by the git root of a
working directory finds a session whose anchor, or any root it touched, is that
root, wherever its working directory drifted.

Files are created with mode 0600 and folders with 0700: the prompt log holds
whatever the owner typed or pasted. Nothing here is ever sent anywhere.

Writing is best effort, like the rest of the plugin's state: an OSError never
stops a hook.

A session folder in which nothing changed for `session_prune_days` days is
deleted when a session starts (`prune`). `index.jsonl` is not rewritten, because
other sessions append to it at the same time: a record whose note is gone is
skipped instead.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from .config import Config

SESSIONS = "sessions"
INDEX = "index.jsonl"
META = "meta.json"
PROMPTS = "prompts.jsonl"
SAFE_ID = re.compile(r"[\w-]{1,128}")


def now_iso(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")


def git_root(cwd: str) -> str:
    """The git toplevel that holds `cwd`, or "" outside a repository.

    It looks for a `.git` entry (a folder, or a file in a worktree or a
    submodule) from `cwd` upwards, without running git: a hook must be fast.
    """
    if not cwd or not os.path.isabs(cwd):
        return ""
    here = os.path.normpath(cwd)
    while True:
        if os.path.lexists(os.path.join(here, ".git")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            return ""
        here = parent


def anchor_for(cwd: str) -> str:
    """The git root of `cwd`, or `cwd` itself outside a repository."""
    return git_root(cwd) or (os.path.normpath(cwd) if cwd else "")


def dirname_for(session: str) -> str:
    """A folder name for `session`: the id itself when it is safe, else a hash of it."""
    if SAFE_ID.fullmatch(session):
        return session
    return "h-" + hashlib.sha256(session.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _open_private(path: Path, append: bool) -> int:
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)  # a file created before by someone else's umask
    except OSError:
        pass
    return fd


def write_private(path: Path, text: str) -> None:
    """Replace `path` with `text`, mode 0600, never half-written. Raises OSError."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = _open_private(tmp, append=False)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def append_private(path: Path, line: str) -> None:
    """Append one line to `path`, mode 0600. Raises OSError."""
    fd = _open_private(path, append=True)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")


def _mkdir_private(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


class SessionStore:
    def __init__(self, root: Path):
        self.root = root  # the plugin's state folder

    @classmethod
    def from_config(cls, cfg: Config) -> SessionStore:
        return cls(cfg.state)

    @property
    def index_file(self) -> Path:
        return self.root / INDEX

    def dir(self, session: str) -> Path:
        return self.root / SESSIONS / dirname_for(session)

    def path(self, session: str, name: str) -> Path:
        return self.dir(session) / name

    # meta.json

    def meta(self, session: str) -> dict:
        try:
            data = json.loads(self.path(session, META).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save_meta(self, session: str, meta: dict) -> None:
        try:
            _mkdir_private(self.dir(session))
            write_private(self.path(session, META), json.dumps(meta, indent=1, sort_keys=True))
        except OSError:
            pass

    def open(self, session: str, cwd: str, transcript: str = "") -> dict:
        """The session's meta, with the anchor set on the first call and `cwd`'s root added.

        Saved only when something changed, so a prompt in a known folder costs
        one small read. A new anchor or root also adds a `session` record to the
        index, so a lookup from that root finds this session.
        """
        meta = self.meta(session)
        changed = rooted = False
        if not meta.get("anchor") and cwd:
            meta.update(session=session, anchor=anchor_for(cwd), first_cwd=cwd, started=now_iso())
            changed = True
        if transcript and meta.get("transcript") != transcript:
            meta["transcript"] = transcript
            changed = True
        if cwd:
            rooted = add_roots(meta, [anchor_for(cwd)])
        if changed or rooted:
            self.save_meta(session, meta)
        if rooted:
            self.index_add(session, meta, "session")
        return meta

    # prompts.jsonl

    def log_prompt(self, session: str, cwd: str, prompt: str, kind: str = "user") -> None:
        """Append the prompt verbatim; `kind` is "user", or "task" for a background task's report."""
        record = {"ts": now_iso(), "kind": kind, "cwd": cwd, "prompt": prompt}
        try:
            _mkdir_private(self.dir(session))
            append_private(self.path(session, PROMPTS), json.dumps(record, ensure_ascii=False))
        except OSError:
            pass

    def prompts(self, session: str) -> list[dict]:
        return _read_jsonl(self.path(session, PROMPTS))

    # index.jsonl

    def index_add(self, session: str, meta: dict, kind: str, path: Path | str = "") -> None:
        record = {
            "session": session, "anchor": meta.get("anchor", ""), "roots": list(meta.get("roots") or []),
            "ts": now_iso(), "kind": kind, "path": str(path),
        }
        try:
            _mkdir_private(self.root)
            append_private(self.index_file, json.dumps(record, ensure_ascii=False))
        except OSError:
            pass

    def index(self) -> list[dict]:
        return _read_jsonl(self.index_file)

    def find(self, cwd: str, kinds: tuple[str, ...] = (), since: float = 0.0,
             exclude: str = "") -> dict | None:
        """The newest index record for `cwd`'s root (its anchor or a root it touched), or None.

        `kinds` limits the record kinds, `since` (epoch seconds) their age, and
        `exclude` leaves out one session (usually the caller's own).
        """
        here = anchor_for(cwd)
        if not here:
            return None
        best = None
        for rec in self.index():
            if kinds and rec.get("kind") not in kinds:
                continue
            if exclude and rec.get("session") == exclude:
                continue
            at = epoch(rec.get("ts"))
            if at is None or at < since:
                continue
            roots = [rec.get("anchor")] + list(rec.get("roots") or [])
            if here in roots and (best is None or at >= best[0]):
                best = (at, rec)
        return best[1] if best else None

    def unfinished(self, cwd: str, since: float = 0.0, exclude: str = "") -> dict | None:
        """The newest `note` record for `cwd`'s root that no later `loaded` or `pointed` record closed."""
        here = anchor_for(cwd)
        if not here:
            return None
        latest: dict[str, tuple[float, dict]] = {}
        closed: dict[str, float] = {}
        for rec in self.index():
            session, at = rec.get("session"), epoch(rec.get("ts"))
            if not isinstance(session, str) or at is None or session == exclude:
                continue
            if rec.get("kind") in ("loaded", "pointed"):
                closed[session] = max(at, closed.get(session, 0.0))
            elif rec.get("kind") == "note" and at >= since and _still_there(rec):
                if here in [rec.get("anchor")] + list(rec.get("roots") or []):
                    if session not in latest or at >= latest[session][0]:
                        latest[session] = (at, rec)
        open_notes = [(at, rec) for s, (at, rec) in latest.items() if at > closed.get(s, -1.0)]
        return max(open_notes, key=lambda t: t[0])[1] if open_notes else None

    # pruning

    def prune(self, days: int, keep=(), now: float | None = None) -> int:
        """Delete session folders in which nothing changed for more than `days` days; returns how many.

        A folder's age is the newest change of anything inside it, so a session
        that still logs prompts is never old. Only real folders directly inside
        `sessions/` whose name is a session folder name are deleted; symlinks,
        files, and the sessions in `keep` (ids) are left alone. 0 days turns it
        off. Never raises on an OSError: a folder that cannot be read or deleted
        is skipped.
        """
        if days <= 0:
            return 0
        cutoff = (time.time() if now is None else now) - days * 86400
        kept = {dirname_for(s) for s in keep if isinstance(s, str) and s}
        try:
            entries = list(os.scandir(self.root / SESSIONS))
        except OSError:
            return 0
        removed = 0
        for entry in entries:
            if entry.name in kept or not SAFE_ID.fullmatch(entry.name):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False) or _newest_change(entry.path) >= cutoff:
                    continue
                shutil.rmtree(entry.path)
                removed += 1
            except OSError:
                continue
        return removed


def add_roots(meta: dict, roots) -> bool:
    """Add new roots to `meta["roots"]`, keeping their order; True when one was new."""
    known = list(meta.get("roots") or [])
    seen = set(known)
    new = []
    for root in roots:
        if root and root not in seen:
            seen.add(root)
            new.append(root)
    if new:
        meta["roots"] = known + new
    return bool(new)


def _raise(exc: OSError) -> None:
    raise exc


def _newest_change(folder: str) -> float:
    """The newest mtime of `folder` and everything in it, without following links; raises OSError."""
    newest = os.lstat(folder).st_mtime
    for base, dirs, files in os.walk(folder, onerror=_raise, followlinks=False):
        for name in dirs + files:
            newest = max(newest, os.lstat(os.path.join(base, name)).st_mtime)
    return newest


def _still_there(rec: dict) -> bool:
    """False for a record whose file was deleted (a pruned session folder); True when it names none."""
    path = rec.get("path")
    return not isinstance(path, str) or not path or os.path.lexists(path)


def epoch(stamp) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _read_jsonl(path: Path) -> list[dict]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            # Not splitlines(): a prompt can hold U+2028 and other line breaks that JSON keeps raw.
            lines = f.read().split("\n")
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out
