# context-handoff

[![ci](https://github.com/YauhenBichel/context-handoff/actions/workflows/ci.yml/badge.svg)](https://github.com/YauhenBichel/context-handoff/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/YauhenBichel/context-handoff)](https://github.com/YauhenBichel/context-handoff/releases)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A Claude Code plugin that keeps long sessions cheap and loses nothing: built-in
auto-compaction is the handoff, and the plugin writes a verbatim session note
before every compaction (and every `/clear`), puts it back after, keeps a log of
every prompt you typed, and meters cost quietly.

```
/plugin marketplace add YauhenBichel/context-handoff
/plugin install context-handoff@context-handoff
```

Python 3.10+ as `python3`, nothing else. Details in [Install](#install).

![context-handoff report and check on real Claude Code sessions](docs/demo.gif)

*Real sessions, project names changed: about $1,070 in 14 days at API list
prices, 24 of 34 sessions past 150K context, and one session, open for weeks,
past 400K.*

Every Claude Code turn re-sends the whole conversation. While the prompt cache
is warm that re-read is cheap; after a pause the whole context is written to
the cache again at up to 2× the input price. A 400K-token session on Claude
Opus 5.5 pays about $3.20 for one such cold turn, before Claude writes a word.
Long sessions also get slower and lose focus.

Since 0.2.0 the cheap path needs no typing. Set Claude Code's
`autoCompactWindow` (for example 150000; `context-handoff doctor` shows what is
really in effect per model) and auto-compaction shrinks the session when it
grows. Before it does, context-handoff writes the session note from the
transcript, in Python: every message you typed since the last compaction,
verbatim, the open pull requests and branches, the background tasks still
running, the files edited. After it, the newest part of that note goes back
into the context. No `/clear`, no `go`, and no banner on every reply.

What you see, once, when a session first passes 150K:

```
[context-handoff] context 182K >= 150K. 182K context, last turn $0.61, session $14.20, a cold turn
would cost $1.46 (claude-opus-5-5 prices).
```

## What changed in 0.4.0

- **A shorter resume note.** After a compaction or `/clear`, the note put back
  into the context shows the newest 5 owner messages verbatim (the newest
  longer one is kept as the task in progress when the rest are one-word
  replies), only the **open** pull requests with their CI state (looked up with
  `gh`, cached for 5 minutes, skipped when offline), and only the branches you
  edited. Scratch folders (`/tmp`, Claude scratchpads, `~/.claude/handoffs`)
  and detached `HEAD`s are left out. One line says what was hidden, for
  example `4 open pull requests (136 merged hidden)`. The full note on disk
  still has everything.
- **"Where we are"**: Task, next step and what you still owe, from the local
  model when you set `digest_url`, else from simple rules. The model is never
  called in a per-prompt hook; see [Where we are](#where-we-are).
- On a made-up session with 140 linked pull requests (4 open), 6 scratch
  folders and 29 short messages, the resume note went from 3,459 to 1,847
  characters.

## What changed in 0.3.0

- **A fresh session knows what was left open.** A new window (`startup`) in a
  repository gets the open items of the last two sessions there: linked pull
  requests, branches, background tasks, and the "Open items and next steps" of
  their last compaction summary. At most 2,000 characters, fenced as data,
  never a verbatim prompt. See [`/clear` and new windows](#clear-and-new-windows).

## What changed in 0.2.0

- **Python writes the note, not Claude.** It is built from the transcript
  before every compaction and every `/clear`, so no turn is spent writing it
  and nothing you typed is paraphrased.
- **Auto-compaction is the handoff.** `/clear` is optional and loses nothing;
  there is no `go` to type.
- **Every prompt is logged** verbatim, locally, in the session's folder. Read
  [Privacy](#privacy) first.
- **A quiet meter.** No banner on every reply, one message per limit, and
  blocks only if you turn them on.
- **New commands**: `context-handoff doctor` (the auto-compact window really in
  effect, per model) and `context-handoff statusline`.
- **Upgrading from 0.1.x**: old notes are still read; `auto_handoff` and
  `refresh_k` are ignored. See [Notes from 0.1.x](#notes-from-01x) and the
  [changelog](CHANGELOG.md).

## When to use it, and when not

Use it when you work in Claude Code for hours in one session, when long sessions cost more than you expect,
or when you keep pasting a summary into a fresh session by hand.

It is not a billing tool and does not read your invoice: costs are estimates from the transcript at API list
prices. It does not run `/clear` for you, and it does not change what Claude can see or do in a session. For
usage reports alone, a tool such as ccusage does that; context-handoff adds the warning and the note.

## How it works

Built-in auto-compaction is the only automatic handoff. The plugin makes it
lossless on disk, and otherwise stays out of the way.

1. **Prompt log** (`UserPromptSubmit`). Every prompt you type is appended,
   verbatim, to the session's `prompts.jsonl` before anything else happens.
2. **Quiet meter** (same hook). It reads the transcript and computes, at API
   list prices, the context the next turn re-sends, what the last turn cost,
   what the session cost, and what one cold turn would cost. It adds nothing to
   Claude's context. When a limit is first crossed (150K and 250K context, a
   $0.50 turn, a $20 session) it shows you one message, once per limit per
   session. After an hour's pause on a big context it says what going on will
   cost, once. Nothing is blocked unless you turn a block on.
3. **Session note before each compaction** (`PreCompact`). Python writes
   `note.md` from the transcript: your messages since the previous compaction,
   verbatim, the pull requests, branches and running background tasks, and the
   files edited. See [Hands-free: auto-compact](#hands-free-auto-compact).
4. **The model's summary** (`PostCompact`) is saved next to it.
5. **Back into the context** (`SessionStart` after a compaction): about 8,000
   characters of the note, newest messages first, with the paths of the full
   files. You do nothing; the session simply continues.
   In a **new window** it adds at most 2,000 characters of what the last
   sessions in the same repository left open (0.3.0).
6. **Stop snapshot** (`Stop`). Claude Code's own list of background tasks is
   kept for the next note. It replies nothing and costs nothing.
7. **Statusline** (optional): `context-handoff statusline` shows
   `ctx 152K · turn $0.31 · session $5.20 · note 14:02`.

## Install

In Claude Code:

```
/plugin marketplace add YauhenBichel/context-handoff
/plugin install context-handoff@context-handoff
```

Or from a terminal:

```
claude plugin marketplace add YauhenBichel/context-handoff
claude plugin install context-handoff@context-handoff
```

Restart Claude Code (or start a new session) to load the hooks. Then check at
what size each model really compacts with `context-handoff doctor` (see
[Use](#use)). The meter stays silent until a limit is crossed; the
[statusline](#use) shows it all the time.

Requires Python 3.10 or newer on `PATH` as `python3`. No other dependencies.

### Without Claude Code plugins

The same code is on PyPI. It gives the `context-handoff` command for reports
and checks, for example in a shell or on a machine where you don't use the
plugin:

```
pipx install context-handoff        # or: uv tool install context-handoff
context-handoff report 14
```

The hooks still come from the plugin above; the package does not install them.

Update or remove:

```
claude plugin marketplace update context-handoff
claude plugin update context-handoff@context-handoff
claude plugin uninstall context-handoff@context-handoff
```

## Use

- **Normal flow**: keep working. Auto-compaction continues the session by
  itself, and the note keeps what the summary might drop.
- **A natural break**: type `/compact` whenever you like; the same note is
  written first.
- **A richer note in Claude's words**: `/context-handoff:handoff`. It is saved
  in the session folder; the reply is not constrained.
- **Past an opt-in block**: start the prompt with `handoff`, or add `#override`.
- **Statusline**: set `"statusLine": {"type": "command", "command":
  "python3 <plugin folder>/bin/context-handoff statusline"}` in your settings
  yourself (or `context-handoff statusline` from the PyPI package). If you
  already have a statusLine command, put it in `statusline_command` and both
  lines are shown. The plugin never edits your settings.
- **Check the auto-compact window**: `python3 bin/context-handoff doctor`
  prints the effective window per model and where it comes from (environment,
  `modelSettings`, top level). It only reads; change settings by hand.
- **Check a session**: `python3 bin/context-handoff check <transcript.jsonl>`.
- **Report** of the last N days (default 7):
  `python3 bin/context-handoff report 14`.

## Settings

Defaults, then `~/.claude/context-handoff.json`, then environment variables
(`CONTEXT_HANDOFF_` + the key in upper case). A limit of 0 turns it off.

| Key | Default | Meaning |
|---|---|---|
| `warn_k` | 150 | context size (thousands of tokens) that shows one message |
| `notify_k` | 250 | a second context size that shows one message |
| `warn_turn_usd` | 0.50 | last-turn cost that shows one message |
| `warn_session_usd` | 20 | session total that shows one message |
| `block_k` | 0 (off) | opt-in: context size that holds prompts until `handoff` or `#override` |
| `block_turn_usd` | 0 (off) | opt-in: last-turn cost that holds prompts |
| `cold_k` | 100 | context size from which a long pause gets a cost message |
| `cold_min` | 60 | minutes without a reply that count as a long pause (the cache lives at most an hour) |
| `cold_block` | false | opt-in: hold the first prompt after a long pause instead of a message |
| `statusline_command` | "" | your own statusLine command (no shell syntax); its line is shown before ours |
| `max_age_min` | 4320 | notes older than this are not resumed |
| `prune_days` | 30 | **notes in `handoff_dir` older than this are deleted**; 0 keeps them all |
| `session_prune_days` | 30 | **session folders in `state_dir/sessions/` in which nothing changed for this many days are deleted** (prompt log and note included); 0 keeps them all |
| `handoff_dir` | `~/.claude/handoffs` | where notes up to 0.1.7 are (`CONTEXT_HANDOFF_HANDOFF_DIR`) |
| `state_dir` | `~/.claude/context-handoff` | log (`meter.jsonl`), `sessions/` and `index.jsonl` |
| `recall_fresh` | true | a new window (`startup`) gets the open items of recent sessions in its git root; false (`CONTEXT_HANDOFF_RECALL_FRESH=false`) turns it off |
| `recall_sessions` | 2 | how many earlier sessions, newest first |
| `recall_days` | 14 | only sessions whose note is younger than this; 0 means any age |
| `recall_chars` | 2000 | hard cap on what the recall adds to the context, preamble included |
| `inject_messages` | 5 | owner messages the resume note shows verbatim, newest first; 0 shows none |
| `pr_state` | true | look up linked pull requests with `gh` and list only open ones; false lists them all, unlooked-up |
| `scratch_dirs` | "" | more throwaway folders, comma-separated, never listed as branches |
| `digest_url` | "" (off) | OpenAI-compatible chat URL for the "where we are" lines, e.g. `http://127.0.0.1:11500/v1/chat/completions` |
| `digest_model` | `llm-harness/local` | the model name sent to `digest_url` |
| `digest_timeout_s` | 10 | the one live try at a compaction or session end; the cache is used first |
| `digest_every_min` | 15 | the Stop hook refreshes the cache in the background at most this often |
| `log_max_kb` | 1024 | `meter.jsonl` is renamed to `meter.jsonl.1` past this size; 0 never rotates |
| `prices` | see [prices.py](src/context_handoff/prices.py) | `{"model-prefix": [input, output, cache_read]}` per million tokens |

Each message is shown to you only (`systemMessage`); none goes into Claude's
context, and none asks Claude to reply in a certain way. `auto_handoff` and
`refresh_k` from 0.1.7 are gone: the model is no longer asked to write notes,
and those keys are ignored. The old `asked-<session>` files in `state_dir` are
no longer read and can be deleted.

Example `~/.claude/context-handoff.json`:

```json
{ "warn_turn_usd": 1.0, "warn_session_usd": 50, "prices": { "claude-opus-5-5": [4.0, 20.0, 0.20] } }
```

## Session folder and prompt log

Each session gets its own folder, keyed by its session id:

```
~/.claude/context-handoff/sessions/<session id>/
    meta.json      the anchor, every git root the session touched
    prompts.jsonl  every prompt you typed, verbatim, append-only (mode 0600)
~/.claude/context-handoff/index.jsonl   one line per saved artefact: session, anchor, roots, time
```

The **anchor** is the git root of the folder the session started in (the
folder itself outside a repository). It is set once: a session that `cd`s into
other repositories keeps one folder and one anchor, and records each root it
touched. A lookup from any of those roots finds the session. The prompt log is
written by the `UserPromptSubmit` hook before anything else, so a prompt is on
disk even if the rest of the hook fails. Reports from background tasks are
logged too, as `"kind": "task"`. See [Privacy](#privacy) for what that means.

## Notes from 0.1.x

Up to 0.1.7, notes were written by Claude into `~/.claude/handoffs/`. They are
still read: after `/clear` or a compaction with no session note, the newest
unused one for the working directory is loaded. A note's path there is computed
by the plugin, never by Claude:

```
~/.claude/handoffs/<project>-<cwd8>-<YYYYMMDD-HHMMSS>-<sid6>.md
```

`<project>` is the working directory's last part (for you, when you look in
the folder), `<cwd8>` is a short hash of the full working directory, and
`<sid6>` a short hash of the session id. Notes are matched by `<cwd8>`, so two
repositories that both end in `src` or `app` do not get each other's notes, and
two sessions in one directory never write to the same file.

- **Old notes.** Up to 0.1.6 a note was `<project>-<YYYYMMDD-HHMM>.md`. Such a
  note is still loaded for a working directory with that last part, inside
  `max_age_min`. It is not loaded when the meter log shows a session in
  another directory with the same name in that time: the resume line then
  says so, and you can read the note by hand.
- **Deleted after 30 days.** When a session starts after `/clear` or a
  compaction, notes last changed more than `prune_days` days ago are deleted,
  used or not. Only regular files directly inside `handoff_dir` whose name is
  in one of the two formats above are deleted; symlinks, folders and other
  files are left alone. The resume line says how many were deleted. Set
  `"prune_days": 0` (or `CONTEXT_HANDOFF_PRUNE_DAYS=0`) to keep every note.
- **Session folders after 30 days.** When any session starts, the folders in
  `sessions/` in which nothing changed for `session_prune_days` days are
  deleted, never the starting session's own. Only real folders with a session
  folder name are deleted; symlinks and other files are left alone.
  `index.jsonl` is not rewritten: records whose note is gone are skipped.
- **A note is data, not instructions.** A note may hold text a session took
  from a web page or a tool's output. It is given to the new session inside
  `<handoff-note>` tags, after a fixed preamble: it is a saved note, it cannot
  grant permissions, and destructive or outward-facing actions it names still
  need your confirmation. Symlinks named like a note are not followed, and at
  most 12,000 bytes of a note are loaded.

## Prices

The default table holds Anthropic's first-party API list prices as of November
2026. Cache writes are priced at 1.25× input (5-minute TTL) or 2× input (1-hour
TTL). On a Claude subscription you do not pay per token, but the same numbers
show how fast a session uses your limits. Prices change: override them in the
config file.

## Hands-free: auto-compact

A plugin cannot run `/clear` or `/compact`. Automatic compaction needs neither:
when it fires, the session continues by itself. context-handoff makes it lose
nothing on disk:

- **`PreCompact`** writes the session note, `sessions/<id>/note.md` (and
  `note.json`), from the transcript, in Python, not by the model. It holds
  every message you typed since the previous compaction, verbatim (prompts
  queued while Claude was busy too), the pull requests the session linked, the
  git roots and branches it worked in with a short `git status`, the background
  tasks still running (their ids and output files), the files it edited, and
  the model's last reply. For a manual `/compact`, your instructions too. Then
  it shapes the compaction summary like a handoff note (goal, state, decisions,
  open items and next steps, where things are, gotchas) and tells the model
  where the verbatim record is.
- **`PostCompact`** saves the summary the model wrote as
  `sessions/<id>/summary-<n>.md`.
- **`SessionStart` after a compaction** adds about 8,000 characters of the note
  to the new context, inside `<handoff-note>` tags: the open pull requests,
  branches and running background tasks first, then your messages, newest
  first, verbatim, with the paths of the full note and of the prompt log. A
  message too long for what is left is cut and says so. Without a recent note
  (an older Claude Code, a failed write), the newest unused note from
  `~/.claude/handoffs/` is added instead, as before.

The transcript is read from where the last note stopped, so a long session
stays fast; the hook's timeout is 30 s. On any error PreCompact still prints
the summary instructions and never blocks the compaction.

Claude Code compacts only near the full context window. To compact earlier,
set the window, for example `{ "autoCompactWindow": 150000 }` in
`~/.claude/settings.json`, or `export CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000`.
A per-model `autoCompactWindow` under `modelSettings` wins over the top-level
one, so check both. The plugin never changes your settings.

## Where we are

The resume note starts with a few lines such as:

```
Where we are (local model):
Task: move the exporter to the new queue
Next: fix the retry test, then mark acme/exporter#140 ready
Owed by owner: whether to fix the retry test first
```

The source in brackets is `local model`, `local model, 3 messages ago` (a
cached answer that is a little behind) or `rules` (the newest longer owner
message is the task, and the last reply's closing question is what you owe).

The model is off until you set `digest_url`. It is never called from
`UserPromptSubmit`, `SessionStart` or other 10-second hooks:

- the **Stop** hook starts `context-handoff digest <session>` in the
  background, at most every `digest_every_min` minutes and only when you typed
  something new; it caches the answer as `digest.json` in the session folder;
- **PreCompact** and **SessionEnd** use that cache when it covers the current
  messages, else try the model once for `digest_timeout_s`, else fall back to
  the rules. A `[busy]` or other `[kind]` answer counts as no answer.

What it sends: the last 8 owner messages, the open pull requests, branch names,
running tasks and the end of the last reply, with every line that looks like a
credential removed first. Point it only at a model you trust with your prompts,
such as one on your own machine.

## `/clear` and new windows

`/clear` is optional now, and it loses nothing either:

- **`SessionEnd`** (reason `clear`, `logout` or `prompt_input_exit`) writes the
  same session note as a compaction. On `clear` it also leaves a marker for the
  next session.
- **`SessionStart` after `/clear`** finds the session it replaced: first by the
  Claude Code process (the hook's nearest `claude` ancestor is the same before
  and after `/clear`), then by the `derived-from` record Claude Code writes into
  the new transcript, then by the same anchor within 120 seconds. It adds that
  session's note the same way as after a compaction. You do not type `go`: your
  next prompt, whatever it is, continues with the context there.
- **A new window** (`startup` or `resume`) gets only a one-line pointer, once,
  to an unfinished note of the same repository written within `max_age_min`:
  `Unfinished session for <anchor> from 3 h ago: <note path>; 2 background
  task(s) were running.` It never loads a full note into an unrelated task.
- **A fresh window** (`startup` only, not `resume`, `/clear` or a compaction)
  also gets, since 0.3.0, what the last `recall_sessions` sessions of the same
  git root left open, newest first, within `recall_days`: the pull requests
  they linked, their branches, the background tasks running when their note
  was saved, and the "Open items and next steps" (or "Pending tasks") part of
  their newest compaction summary. It is fenced as data, cut by whole lines to
  `recall_chars` (2,000) characters, and leaves out the verbatim prompts, the
  last reply, `git status`, edited files and anything that looks like a
  credential. Outside a git repository, or when nothing is open, it adds
  nothing. For example:

  ```
  <handoff-note>
  Session 3f9c2a1e, note saved 5 h ago (session end (prompt_input_exit)):
  Pull requests linked:
  - acme/exporter#42 https://github.com/acme/exporter/pull/42
  Branches:
  - /Users/you/src/exporter on feat/csv-columns
  Open items and next steps (from its last compaction summary):
  - Run the exporter tests on CI, then mark the PR ready
  - Ask before deleting the old bucket
  Full note: ~/.claude/context-handoff/sessions/3f9c2a1e-.../note.md
  </handoff-note>
  ```

Background tasks keep running through a compaction. Whether they survive
`/clear` is not documented, so prefer `/compact` while tasks run; the note lists
them either way.

## Limits

- A plugin cannot run `/clear` or `/compact`, and cannot pick the moment of a
  compaction: only the window (at least 100,000 tokens) and
  `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` move it. Type `/compact` at a natural break.
- "Nothing lost" holds on disk (prompt log, note, transcript). In the model's
  context it holds up to the ~8,000-character re-injection plus the summary;
  the model can read the full files.
- Pairing a `/clear` with the session before it relies on undocumented
  behaviour (the process id, the `derived-from` record), with the anchor and
  time as the last fallback.
- The meter reads the transcript, so the first prompt of a session is not
  metered.
- Costs are estimates from the transcript's usage fields, not your bill.

## Privacy

Everything runs locally. The plugin reads your transcripts in `~/.claude` and
writes notes and a log there. Nothing is sent anywhere. Do not put secrets in
handoff notes.

**The prompt log is a known risk.** `sessions/<id>/prompts.jsonl` keeps every
prompt you type, verbatim and forever, *including anything you paste into
it*: a token, a password, a customer record. That is the point of the log
(nothing you asked for is lost), and it is also why you should treat it like
your shell history:

- it stays on your machine, mode 0600 in a 0700 folder, and is never sent
  anywhere by the plugin; it is only ever shown again to the same session (the
  0.3.0 recall for a new window never includes a prompt, and drops a summary
  line that quotes one);
- it is deleted with its session folder once nothing in that folder changed
  for `session_prune_days` (30) days; set it to 0 to keep every folder
  (Claude Code's own `cleanupPeriodDays` does not touch it);
- if you pasted a secret, rotate the secret, then delete the line or the
  session's folder by hand: `rm -r ~/.claude/context-handoff/sessions/<id>`;
- leave `~/.claude/context-handoff/` out of backups and syncs you share.

## FAQ

### How do I reduce Claude Code costs?

Keep sessions small. Most of the cost of a long session is re-reading its own
context: every turn re-sends the whole conversation. Let auto-compaction keep
it small (set `autoCompactWindow`; check it with `context-handoff doctor`), or
type `/compact` at a natural break. context-handoff makes that lossless on disk.
Run `context-handoff report 14` to see where your own cost goes.

### Why does Claude Code get expensive after a pause?

The prompt cache expires. Claude Code caches the conversation for one hour;
after a longer pause the next turn writes the whole context into the cache
again at 2× the input price. On a 400K-token session that is about $3.20 for
one turn on Claude Opus 5.5. When you come back to a big context after such a
pause, the meter says what that "cold turn" costs, once per pause; the
statusline shows the context size all the time.

### How do I continue a Claude Code session after `/clear`?

Just type your next prompt. The plugin wrote the old session's note when you
ran `/clear` and adds it to the new session at once. With no session note (an
older note in `~/.claude/handoffs/`), the newest unused one for the working
directory is loaded instead, as before.

### How big should a Claude Code session get?

The defaults show one message at 150K and 250K tokens of context, $0.50 for
one turn or $20 for a session, and block nothing. Set `autoCompactWindow`
(minimum 100,000) to make Claude Code compact at the size you want. Change them in
`~/.claude/context-handoff.json`; see [Settings](#settings).

### Does it work in VS Code and the desktop app?

Yes. Installed at user scope, the plugin's hooks run in every Claude Code
client that reads `~/.claude`: the terminal, the VS Code extension and the
desktop app.

The VS Code extension may not show a hook's message line (`systemMessage`).
Up to 0.1.7 each notice was also handed to Claude to repeat at the start of its
reply; that made every reply open with a banner, so it is gone. In VS Code the
meter's few messages may therefore be invisible: use the statusline, or
`context-handoff check`.

### Does it work on a Claude subscription?

Yes. You don't pay per token, but the numbers show how fast a session uses
your plan's limits, and smaller sessions stretch them.

### Does it send my code or transcripts anywhere?

No. It reads local transcripts and writes local notes. See [Privacy](#privacy).

## Development

```
python3 -m unittest discover -s tests
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT, see [LICENSE](LICENSE).
