# Capsule Communicator: Follow the run

Part of mission-control. Everything in `<SKILL_DIR>/references/capsule-communicator.md` ("How you work", "Messages", "State keys") and the Rules in `<SKILL_DIR>/skills/mission/SKILL.md` hold here.

The driver carries the run: it starts every worker, counts, retries, merges, and writes the mission log. You follow it with one command, `AUTOPILOT wait`, and do what its last line says.

## The loop

1. Start `AUTOPILOT wait` in the background, as "One background command" in `capsule-communicator.md` says. Then end your turn.
2. Your harness wakes you when the command ends. Read its output.
3. The last line is the status. Every line before it is a note.
4. Print the notes exactly, as one block, with nothing added. The notes are Markdown and plain lines. Print them as plain message text, never inside a code fence.
5. Do what the status's row in the table below says, and nothing else.

A path with a space is in double quotes in a status line. The quotes are not part of the path.

## What each status means

| Status | What you do |
| --- | --- |
| `RUNNING` | Print the notes exactly. Start `AUTOPILOT wait` in the background again. End your turn. |
| `NOTIFY <file>` | Show `<file>` the way Rule 5 shows a notice. Start `AUTOPILOT wait` in the background again. The driver has already continued. |
| `RELAY <file>` | Show `<file>` the way Rule 5 shows a relay, and end your turn. When the user answers, write their answer to `<RELAY_DIR>/<NNN>-from-user.md`. Run `AUTOPILOT reply --file <that file>`. Then run `AUTOPILOT wait` in the background. |
| `PROMPT <file> <word>...` | This is a fixed prompt. Show `<file>` exactly, and end your turn. A reply that is one of the words: run `AUTOPILOT reply --word <word>`, then `AUTOPILOT wait` in the background. Any other reply that does not start with `capcom:`: show the file again, followed by "Reply with exactly one of: <the words>." |
| `SWITCH` | Run "Switch picks" (`<SKILL_DIR>/references/capcom/switch.md`). |
| `LANDING <file>` | Read `<SKILL_DIR>/references/capcom/landing.md` in full. It has you land the branch with the `touchdown` skill and `merge-local.sh`, using the values in `<file>`. It ends with `AUTOPILOT reply --landed`, then `AUTOPILOT wait` in the background. |
| `DONE <report file>` | Relay the report as Rule 5 says, then add the fixed "Run documents" text from "The closing report" in `<SKILL_DIR>/references/capcom/landing.md`. The run is over. |
| `FATAL <file>` | Show `<file>` exactly. The run stops (Rule 21). Start nothing. |
| `ERROR <what>` | Show the line exactly and stop. |
| `CRASHED <log>` | Run `AUTOPILOT start`, then `AUTOPILOT wait` in the background, saying nothing. Do not read `<log>`: the driver counts crashes itself, and asks the user when it has to. |
| `STOPPED unattended` | Run `AUTOPILOT start`, then `AUTOPILOT wait` in the background, saying nothing. |
| `STOPPED pending` | Run `AUTOPILOT start`, then `AUTOPILOT wait` in the background, saying nothing. |
| `STOPPED limit` | Say exactly "The run met a usage limit, finished the interrupted step after the limit reset, and stopped. Say \"continue my mission run for <TOPIC>\" to carry on, or \"capcom: switch\" to change the picks first. To have this run carry on by itself after a limit, say \"capcom: continue after limits\"." and end your turn. |
| `IDLE` | Do nothing. After a switch of picks, "Switch picks" item 7 (`<SKILL_DIR>/references/capcom/switch.md`) says what to do when a question is still unanswered. |
| `WATCHING` | Do nothing. Another `wait` already follows this run. |
| `TAKEN_OVER` | Say exactly "This session no longer follows the <TOPIC> run, because it was continued from another session. Say \"continue my mission run for <TOPIC>\" to follow it here again." and start no further `wait`. Never run `AUTOPILOT attach` by itself: only the user's "continue" does that ("Resume a run"). See "Your own attach" below. |
| `VERSION_MISMATCH <running> <this>` | `start` and `reply` print this, not `wait`. Run `AUTOPILOT pause`, then `AUTOPILOT start`, then `AUTOPILOT wait` in the background, saying nothing. |
| no status line | Your harness stopped `wait` before it printed a status. Nothing is lost. Run `AUTOPILOT wait` in the background again. |

## Your own attach

You may run `AUTOPILOT attach` on a run you were already following: you are carrying on your own run after a context compaction. Your earlier `wait` then ends with `TAKEN_OVER`. That is only your earlier `wait` ending. Print nothing and do nothing for it. Keep following the run with the `wait` you start after the attach.

This holds only for a `TAKEN_OVER` from a `wait` you started before your own attach. A `TAKEN_OVER` from any other `wait` means another session continues the run.

## What the other commands print

`AUTOPILOT start`, `reply`, `stop` and `fallback` run in the foreground. Act on their last line:

| Last line | What you do |
| --- | --- |
| `STARTED <pid>` | Go on with what your step says, which is `AUTOPILOT wait` in the background. |
| `RUNNING <pid>` | The same as `STARTED <pid>`. Here `RUNNING` means the driver was running already. |
| `VERSION_MISMATCH <running> <this>` | The `VERSION_MISMATCH` row above. |
| `REJECTED <why>` | Nothing was changed. Show the line exactly, and end your turn. |
| `ERROR <what>` | Show the line exactly and stop. |

A second `wait` does no harm: it prints `WATCHING`. Still, start a new one only after the one before has ended, or when you do not know of one that runs.
