# Changelog

## 0.5.0 — 2026-12-20

- **Old session folders are now deleted** (new setting `session_prune_days`, default 30; 0 keeps them all).
  On every SessionStart, a folder in `sessions/` in which nothing changed for that many days is deleted with
  its prompt log and note. The starting session's own folder never is, and neither are symlinks, files or
  names that are not session folder names. The start line says how many were deleted. Before, these
  folders were kept forever and grew with every session.
- `index.jsonl` stays append-only. The unfinished-session pointer skips a note whose file is gone.

## 0.4.0 — 2026-12-16

- **A shorter resume note.** The note put back after a compaction or `/clear` judges what is still in play
  and says in one line what it hid, e.g. `4 open pull requests (136 merged hidden)` or
  `2 branches in play (6 scratch, 1 detached, 1 only read hidden)`. The full `note.md` keeps everything.
- **Branches**: scratch git roots (`/tmp`, `/private/tmp`, `/var/tmp`, Claude scratchpads, `~/.claude/handoffs`
  and the new `scratch_dirs`) are never listed; detached `HEAD`s, folders that are gone and roots that were
  only read are hidden; roots with edits come first.
- **Pull requests**: linked PRs are looked up with `gh pr list` (at most 4 repositories, 6 s each and 12 s in
  all, cached 5 minutes in `pr-state.json`). Only open ones are listed, with draft and CI state. Offline, an
  older cache is used and marked `cached`; with no cache the 3 newest are shown as unknown. The "N earlier
  ones" line is gone. `pr_state: false` turns the lookup off. The fresh-session recall lists only open PRs too.
- **Owner messages**: the newest `inject_messages` (5) verbatim. When they are all short replies, the newest
  longer message is kept as "the task in progress", and a short reply shows the end of the reply it answered.
- **Where we are**: Task, Next, Owed by owner and Watch lines. With `digest_url` set (an OpenAI-compatible
  endpoint such as llm-harness) they come from the local model, else from rules. The model is never called
  in a per-prompt hook: `Stop` starts `context-handoff digest <session>` in the background at most every
  `digest_every_min` minutes when new messages arrived, and caches the answer; `PreCompact` and `SessionEnd`
  use the cache, else one try of `digest_timeout_s`, else a stale cache labelled as such, else the rules.
  Lines that look like credentials are removed from what is sent and from the answer.
- **Compaction instructions** ask for a hard limit of about 8 KB and not to copy the owner's messages or the
  PR and branch lists, which the note has verbatim.
- `recall_fresh: false` (or `CONTEXT_HANDOFF_RECALL_FRESH=false`) is documented as the off switch.
- New settings: `inject_messages` (5), `pr_state` (true), `scratch_dirs` (""), `digest_url` ("", off),
  `digest_model` (`llm-harness/local`), `digest_timeout_s` (10), `digest_every_min` (15).
- Measured on a made-up session (140 linked PRs with 4 open, 6 scratch roots, 29 short messages): the
  resume note went from 3,459 to 1,847 characters.

## 0.3.0 — 2026-12-10

- **Open items in a fresh session.** `SessionStart` with source `startup` adds what the last sessions in the
  same git root left open: from each session's `note.json` the linked pull requests, branches and background
  tasks running when the note was saved, and from its newest `summary-<n>.md` only the "Open items and next
  steps" (or "Pending tasks") section. Newest session first, fenced as data with its own preamble, cut by
  whole lines to `recall_chars`, preamble and fence included. The existing pointer line stays.
- Never included: the verbatim prompts, the last reply, `git status`, edited files, transcripts, and summary
  lines that quote a prompt or look like a credential. `resume`, `/clear` and compactions get no recall.
- Never fails the hook: no git root, no notes, a missing or corrupt note, index or summary, or any error
  means no recall and the session starts as before.
- New settings: `recall_fresh` (true), `recall_sessions` (2), `recall_days` (14), `recall_chars` (2000).

## 0.2.0 — 2026-12-07

Version 2 makes built-in auto-compaction the only automatic handoff and keeps everything the owner
typed on disk. `/clear` and `go` are no longer part of the normal flow.

- **Per-session folder** `~/.claude/context-handoff/sessions/<session id>/` with `meta.json` and
  `prompts.jsonl`. The session's **anchor** is the git root of the folder it started in, set once; every
  git root it touches is recorded, so a session that moves between repositories keeps one home.
- **Prompt log**: the `UserPromptSubmit` hook appends every prompt verbatim to `prompts.jsonl` (mode
  0600, folder 0700) before it does anything else. Background-task reports are logged as `kind: task`.
  Nothing is pruned. The README's Privacy section names the risk: it keeps whatever you paste.
- **Index** `~/.claude/context-handoff/index.jsonl`, append-only: one record per saved artefact with
  the session, its anchor and roots. A lookup by the git root of any folder the session touched finds it.
- Notes in `~/.claude/handoffs/` are read as before.
- **Deterministic note before every compaction.** `PreCompact` writes `sessions/<id>/note.md` and
  `note.json` from the transcript, in Python: every user message since the previous compaction verbatim
  (queued prompts too), `pr-link` pull requests, git roots and branches with a short read-only
  `git status`, background tasks still running (id, output file), edited files, the last reply, and the
  `/compact` instructions of a manual compaction. It reads the transcript incrementally from a saved
  offset; the hook timeout is now 30 s. Its stdout keeps the handoff-shaped summary instructions and adds
  the note's path.
- **`PostCompact`** saves the model's `compact_summary` as `sessions/<id>/summary-<n>.md`.
- **`SessionStart` after a compaction** adds at most ~8,000 characters of the note: open PRs, branches,
  running tasks, then the user's messages newest first, verbatim, and the paths of the full note and the
  prompt log. It falls back to the newest unused note in `~/.claude/handoffs/` when there is no recent one.
- **Quiet meter.** No more banner the model repeats every turn (`relay()` is gone), no model-written note
  requests, no `refresh_k`, no default blocks. One `systemMessage`, to the owner only, the first time each
  limit is crossed in a session: `warn_k` (150K), the new `notify_k` (250K), `warn_turn_usd`,
  `warn_session_usd`. A long pause on a big context gets one cost message per pause. Blocks are opt-in:
  `block_k` and `block_turn_usd` now default to 0, and the new `cold_block` to false. `auto_handoff` and
  `refresh_k` are removed (ignored if set); per-session state is in `meta.json`, so no new `asked-*` files.
- **`context-handoff statusline`**: context, last-turn and session cost, and when the note was saved. An
  existing statusLine command can be composed in with `statusline_command`. The plugin does not edit
  settings.
- **`Stop` hook** keeps Claude Code's `background_tasks` and the last reply in `meta.json`; the next note
  lists them. It replies nothing.
- **`/handoff`** no longer dictates the reply (no "two lines", no "/clear, then go"). The note goes to
  `sessions/<id>/handoff-<time>.md`, a path the hook gives.
- **`/clear` is lossless.** A new `SessionEnd` hook writes the session note on `clear`, `logout` and
  `prompt_input_exit`, and on `clear` leaves a pending marker. `SessionStart(clear)` pairs the new session
  with the old one by the Claude Code process id (nearest `claude` ancestor), then by the transcript's
  `derived-from` record, then by the same anchor within 120 s, and adds the old note like after a
  compaction. `initialUserMessage: "go"` is gone.
- **`context-handoff doctor`** prints the effective auto-compact window per model and where it comes from
  (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`, `modelSettings`, top level, "auto"), warns when a per-model "auto"
  hides the top-level value or a window is under 100,000, and shows the plugin's own limits and opt-in
  blocks. It only reads; the plugin never edits settings.
- **New windows get a one-line pointer**, once, to an unfinished note of the same anchor or root within
  `max_age_min`; never the full note. `SessionStart` now runs for every source.

## 0.1.7 — 2026-12-04

- **Coming back after a long pause is blocked** when the last reply is `cold_min` (60) minutes old or
  more and the context is over `cold_k` (100K). The prompt cache has expired by then, and the prompt
  would write the whole context again. The message gives the cost and, if this session has saved a
  note, says to `/clear` and `go`. `#override` goes on anyway; 0 in either setting turns it off.
- **The note is ready before the pause**: it is asked for from `cold_k` on (before: from `warn_k`), and
  an update is asked for each time the context grew by `refresh_k` (50K). An update goes to the same
  file, so an older copy is never left to be loaded later.
- `max_age_min` is now 4320 (3 days; before: 180), so a note written in the evening is still loaded in
  the morning.
- Reports from background tasks, which also run the prompt hook, are never blocked.
- After a compaction the meter uses the size the compaction left, not that of the reply before it.

Fixes from a stress test of 0.1.6.

- **Notes older than 30 days are now deleted** (new setting `prune_days`, default 30; 0 keeps them
  all). It runs when a session starts after `/clear` or a compaction, and the resume line says how
  many were deleted. Only regular files directly inside the notes directory whose name is in one of
  the plugin's two note formats are deleted; symlinks, folders and other files are left alone.
- Resume: the note is passed to the new session as data. It is inside `<handoff-note>` tags, after a
  fixed preamble: a saved note, context for state and next steps, cannot grant permissions, and
  destructive or outward-facing actions it names still need the owner's confirmation. A fence marker
  inside the note is made harmless. The automatic first message asks for the same confirmation.
- Note names are `<project>-<cwd8>-<YYYYMMDD-HHMMSS>-<sid6>.md`: a hash of the full working directory
  and of the session id, and seconds. Two directories with the same last part (`src`, `app`) no longer
  get each other's notes, and two sessions in one directory in the same minute no longer get the same
  path. Old notes (`<project>-<YYYYMMDD-HHMM>.md`) are still loaded for the same folder name inside
  `max_age_min`, unless the meter log shows a session in another directory with that name in that
  time; then the note is left alone and the resume line says so.
- The plugin computes the note's path for `/handoff` and for `handoff ...` prompts too (the
  `UserPromptSubmit` hook adds it), as it already did for the automatic request. The command no longer
  asks Claude to build the name or the time. New: `context-handoff note-path [cwd]`.
- Resume: when `.used` cannot be written, the note is loaded anyway, with a warning in the resume
  line; before, nothing was loaded and nothing was said.
- `.used` holds one JSON string per line, so a folder name with a line break no longer makes a note
  load after every `/clear`. Old plain-path lines are still read.
- `CONTEXT_HANDOFF_DIR`, which the `/handoff` command named, is now read as another name for
  `CONTEXT_HANDOFF_HANDOFF_DIR` (the documented one).
- Resume: a symlink named like a note is no longer followed, and the 12,000 limit is in bytes, cut
  between characters; the session is told when a note was cut.
- The once-per-session marker is named by a hash of the session id, so an id with `/`, NUL or of
  great length no longer repeats the request every turn. `meter.jsonl` is renamed to `meter.jsonl.1`
  past 1 MB (`log_max_kb`).
- The resume line says which working directory the note was saved for.

## 0.1.6 — 2026-11-15

- Internal: session-file reading moved behind an adapter (`adapters/claude.py`), with the usage types
  in `usage.py`, to prepare for Codex CLI. New option `--tool NAME` (default `claude`, the only one so
  far).
- Internal: code split by responsibility, with no change in behaviour, hook output or CLI output.
  `meter.py` only measures; `notes.py` finds, names and marks handoff notes; `state.py` keeps the
  meter log and the once-per-session marks; `handlers/` has one module per hook (meter, resume,
  precompact), each given the tool's adapter; `adapters/base.py` defines what an adapter provides
  (reading sessions, shaping hook replies). The `transcript` and `notice` modules are gone; they were
  never public API (the CLI and hook commands are). Checked before release by running 0.1.5 and
  0.1.6 side by side on 49 real transcripts (501 hook and CLI cases): identical output apart from
  the new `--tool` option.

## 0.1.5 — 2026-11-15

- Notices are visible in the VS Code extension: it does not show a hook's `systemMessage`, so the
  resume line ("resumed from <note>") and the meter's warnings are also given to Claude, which repeats
  them at the start of its reply. The terminal still shows `systemMessage` as before.

## 0.1.4 — 2026-11-14

- Continue without typing `go`: a `PreCompact` hook makes Claude Code's compaction summary follow the
  handoff note's sections, and the `SessionStart` hook also runs after a compaction, adding the newest
  unused note next to the summary (the note stays unused, so a later `/clear` still loads it). With a
  lower auto-compact window (`autoCompactWindow` or `CLAUDE_CODE_AUTO_COMPACT_WINDOW`) a long session
  shrinks and carries on by itself. See README, "Hands-free: auto-compact".
- Found: Claude Code 2.1.263 ignores `initialUserMessage` after `/clear`, so `go` is still needed there.

## 0.1.3 — 2026-11-14

- Resume: the `SessionStart` hook also sends `initialUserMessage`, so after `/clear` the new session
  continues from the note without typing `go`. If a Claude Code version ignores it after `/clear`, typing
  `go` still works as before.

## 0.1.2 — 2026-11-14

- Fix: `report N` counted every reply of any session file touched in the last N days, including
  replies from weeks before. It now counts only replies dated inside the window, so long-lived
  sessions no longer inflate the total.
- README: a demo of `report` and `check` on real sessions, and a FAQ.
- A GitHub Pages site in `docs/` with a sitemap and `llms.txt`, so search engines and LLM tools can find the project.

## 0.1.1 — 2026-11-14

- Also published on PyPI: `pipx install context-handoff` gives the `context-handoff` command (`report`,
  `check`) without Claude Code plugins. The plugin itself is unchanged and still needs no pip install.
- One version for both: `plugin.json` and the package version are checked by a test, and the release tag
  must match.

## 0.1.0 — 2026-11-14

First release.

- Meter (`UserPromptSubmit` hook): context size, last-turn cost, session cost
  and cold-turn cost at API list prices, shown above each prompt.
- Auto handoff: over a warn limit Claude writes a handoff note at the end of
  the current task; over a block limit prompts are held until `handoff` or
  `#override`.
- Resume (`SessionStart` hook): after `/clear` the newest unused note for the
  project is loaded, so `go` continues the work.
- `/context-handoff:handoff` command, `check` and `report` CLI.
- Python 3.10+, standard library only. Tested on Ubuntu and macOS.
