---
description: Write a richer handoff note for this session, in your own words, next to the plugin's verbatim note
---

The context-handoff plugin already keeps this session's record without you: every prompt verbatim, and a note written from the transcript before each compaction. This command asks for something it cannot write itself: a handoff note in your own words, for whoever continues this work.

Save it to the path the context-handoff hook gave you in this turn: the line that starts with `[context-handoff] Handoff note path:`. Use that path exactly as given and write one file only. If this turn has no such line (the hook did not run), run `python3 "${CLAUDE_PLUGIN_ROOT}/bin/context-handoff" note-path` once and use the path it prints. Create the folder if needed. Write only what the next session cannot get from the repository, git history or the plugin's verbatim note:

- **Goal**: what the owner asked for, in one or two lines.
- **State**: what is done and verified, what is half-done, and what is unverified.
- **Decisions made**, with the reason, so they are not re-litigated.
- **Open items and next steps**, in order.
- **Where things are**: branches, PR numbers, files, services, commands to re-check state.
- **Gotchas** found this session.

No code dumps or logs: point to files and commits instead. Do not include secrets, keys, tokens or personal data.

$ARGUMENTS

Then tell the owner where the note is, and answer anything else they asked in the same message as you normally would.
