"""'Where we are': a few lines on the task in progress, the next step and what the owner still owes.

Two ways to write it, the same shape either way:

  * **the local model**, when `digest_url` is set (an OpenAI-compatible chat
    endpoint such as llm-harness's `http://127.0.0.1:11500/v1/chat/completions`).
    It gets the owner's recent messages, the open PRs and branches, the running
    tasks and the end of the last reply, with every line that looks like a
    credential removed first. Lines that look like credentials are also removed
    from its answer.
  * **rules**, always available: the newest substantial owner message is the
    task, and the last reply's closing question, if it asked one, is what the
    owner still owes.

The model is never called from a per-prompt hook. The Stop hook starts a
background pass (`context-handoff digest <session>`) at most every
`digest_every_min` minutes and only when new owner messages arrived; the result
is cached as `digest.json` next to the note. PreCompact and SessionEnd use the
cache when it covers the current messages, else try the model once with a
short `digest_timeout_s`, else fall back to the rules. A `[busy]`, `[offline]`
or any other bracketed `[kind]` answer counts as no answer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config
from .judge import substantial
from .recall import _SECRET
from .sessions import PROMPTS, SessionStore, write_private

DIGEST = "digest.json"
LOCK = "digest.lock"
LOCK_S = 600
MAX_CHARS = 700  # what the note shows of the digest
MESSAGE_CHARS = 1500  # per owner message sent to the model
REPLY_CHARS = 1500
MESSAGES = 8
_KIND = re.compile(r"^\s*\[[a-z-]+\]")

PROMPT = """\
You read the recent state of a coding session and write a short status for whoever continues it.
Write at most 5 lines, plain text, no Markdown headings, in this form:
Task: <what the owner is asking for right now, one line>
Next: <the very next step>
Owed by owner: <a decision or answer the owner still has to give, or "nothing">
Watch: <one risk or open item worth remembering, or leave the line out>
Use exact names, numbers and paths from the input. Do not invent anything. Never repeat a secret.

{body}"""


def _safe_lines(text: str) -> str:
    return "\n".join(ln for ln in (text or "").splitlines() if not _SECRET.search(ln))


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def model_input(note: dict) -> str:
    """The text sent to the model: only what the note already holds, credential-like lines removed."""
    parts = ["Owner messages, oldest first:"]
    for m in note.get("messages", [])[-MESSAGES:]:
        parts.append("- " + _clip(_safe_lines(m.get("text", "")), MESSAGE_CHARS))
    prs = note.get("prs_open") or []
    if prs:
        parts.append("Open pull requests:")
        parts += [f"- {p.get('repo')}#{p.get('number')} {p.get('ci') or ''}".rstrip() for p in prs]
    if note.get("branches"):
        parts.append("Branches in play: " + ", ".join(f"{os.path.basename(r)}:{b}" for r, b in note["branches"]))
    for t in note.get("running", []):
        parts.append(f"Running background task: {_clip(_safe_lines(str(t.get('description') or '')), 200)}")
    if note.get("last_reply"):
        parts.append("End of the assistant's last reply:")
        parts.append(_safe_lines(note["last_reply"][-REPLY_CHARS:]))
    return "\n".join(parts)


def _post(url: str, model: str, prompt: str, timeout: float) -> str | None:
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                       "temperature": 0.1, "max_tokens": 300}).encode()
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - the owner's own endpoint
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return str(data["choices"][0]["message"]["content"])
    except (OSError, ValueError, KeyError, IndexError, TypeError, urllib.error.URLError):
        return None


ASK = _post  # tests replace this with a fake model


def ask_model(cfg: Config, note: dict, timeout: float) -> str | None:
    """The model's digest, cleaned; None when it is off, fails, times out or answers with a [kind] line."""
    if not cfg.digest_url or timeout <= 0:
        return None
    answer = ASK(cfg.digest_url, cfg.digest_model, PROMPT.format(body=model_input(note)), timeout)
    if not answer or not answer.strip() or _KIND.match(answer):
        return None
    lines = [ln.strip() for ln in _safe_lines(answer).splitlines() if ln.strip() and not ln.startswith("#")]
    text = "\n".join(lines[:5])
    return _clip(text, MAX_CHARS) if text else None


def rules(note: dict) -> str:
    """The deterministic digest: the newest substantial message as the task, a closing question as owed."""
    lines = []
    task = next((m for m in reversed(note.get("messages", [])) if substantial(m.get("text", ""))), None)
    if task:
        first = next((ln.strip() for ln in task["text"].splitlines() if ln.strip()), "")
        lines.append("Task: " + _clip(_safe_lines(first) or "(see the owner's messages)", 240))
    reply = (note.get("last_reply") or "").strip()
    if reply:
        last = [ln.strip() for ln in reply.splitlines() if ln.strip()][-1]
        if last.endswith("?") and not _SECRET.search(last):
            lines.append("Owed by owner: " + _clip(last, 240))
    return "\n".join(lines)


def key(note: dict) -> list:
    """What a cached digest covers: the compaction segment and how many messages it had."""
    return [int(note.get("compactions") or 0), len(note.get("messages") or [])]


def load(store: SessionStore, session: str) -> dict | None:
    try:
        data = json.loads(store.path(session, DIGEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("text"), str) else None


def prompt_log_size(store: SessionStore, session: str) -> int:
    """The prompt log's size: it grows with every owner message, and a stat is all it costs."""
    try:
        return store.path(session, PROMPTS).stat().st_size
    except OSError:
        return 0


def save(store: SessionStore, session: str, note: dict, text: str) -> dict:
    data = {"ts": time.time(), "key": key(note), "text": text, "source": "local model",
            "prompts_size": prompt_log_size(store, session)}
    try:
        store.dir(session).mkdir(parents=True, exist_ok=True, mode=0o700)
        write_private(store.path(session, DIGEST), json.dumps(data, ensure_ascii=False))
    except OSError:
        pass
    return data


def for_note(cfg: Config, store: SessionStore, session: str, note: dict, live: bool = True) -> dict:
    """{"text", "source"} for a note being written: cache, then one short model call, then rules."""
    cached = load(store, session)
    if cached and cached.get("key") == key(note):
        return {"text": cached["text"], "source": "local model"}
    if live:
        text = ask_model(cfg, note, cfg.digest_timeout_s)
        if text:
            save(store, session, note, text)
            return {"text": text, "source": "local model"}
    if cached and (cached.get("key") or [None])[0] == key(note)[0]:
        behind = key(note)[1] - int((cached.get("key") or [0, 0])[1])
        return {"text": cached["text"], "source": f"local model, {behind} messages ago"}
    return {"text": rules(note), "source": "rules"}


def due(cfg: Config, store: SessionStore, session: str, prompts_size: int, now: float | None = None) -> bool:
    """True when a background pass is worth starting: model on, new messages, not too soon, none running."""
    if not cfg.digest_url or cfg.digest_every_min <= 0 or prompts_size <= 0:
        return False
    now = time.time() if now is None else now
    cached = load(store, session) or {}
    if int(cached.get("prompts_size") or -1) == prompts_size:
        return False
    if now - float(cached.get("ts") or 0) < cfg.digest_every_min * 60:
        return False
    try:
        return now - store.path(session, LOCK).stat().st_mtime > LOCK_S
    except OSError:
        return True


def start_background(store: SessionStore, session: str, transcript: str) -> bool:
    """Start `context-handoff digest` detached; it never holds up the hook that starts it."""
    try:
        store.dir(session).mkdir(parents=True, exist_ok=True, mode=0o700)
        write_private(store.path(session, LOCK), str(os.getpid()))
        src = str(Path(__file__).resolve().parents[1])
        env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
        subprocess.Popen(  # noqa: S603 - our own entry point, fixed arguments
            [sys.executable, "-m", "context_handoff", "digest", session, transcript],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, env=env,
        )
        return True
    except OSError:
        return False


def background(cfg: Config, session: str, transcript: str, timeout: float = 90) -> str:
    """The background pass: read the transcript without writing, ask the model, cache the answer."""
    from . import record  # record imports this module

    store = SessionStore.from_config(cfg)
    try:
        state = record.update(store, session, transcript or store.meta(session).get("transcript", ""), save=False)
        note = record.load_note(cfg, session) or {}
        note = dict(note, messages=state["messages"], last_reply=state["last_reply"],
                    compactions=state.get("compactions", 0), running=[])
        text = ask_model(cfg, note, timeout)
        if text:
            save(store, session, note, text)
        return text or ""
    finally:
        try:
            store.path(session, LOCK).unlink()
        except OSError:
            pass


__all__ = ["background", "ASK", "ask_model", "due", "for_note", "model_input", "rules", "start_background"]
