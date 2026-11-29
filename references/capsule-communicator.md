# Capsule Communicator: the whole run

Part of mission-control. The Rules in `<SKILL_DIR>/skills/mission/SKILL.md` (or `<SKILL_DIR>/SKILL.md` in a flat install) hold throughout.

## How you work

- **You decide nothing yourself.** Every file says what to run and how to branch. You branch only on a command's exit code and last line, or on a value in the state file. Every question about the work goes to the Flight Director, and the driver takes it there.
- **The driver carries the run.** The driver is one process that `AUTOPILOT start` starts, apart from your session. It starts every worker, the Flight Director included. It counts, retries, checks the trees, runs the checks, merges, and writes the mission log. You follow it and answer it.
- **`AUTOPILOT`** means `python3 -I <SKILL_DIR>/scripts/autopilot.py`. Every subcommand takes `--state <RUN_DIR>/state.json`: `AUTOPILOT wait` stands for `AUTOPILOT wait --state <RUN_DIR>/state.json`. Put a path with a space in double quotes.
- **One background command.** You run exactly one command in the background: `AUTOPILOT wait`, that is `python3 -I <SKILL_DIR>/scripts/autopilot.py wait --state <RUN_DIR>/state.json`. Every other command runs in the foreground and ends soon.
  - Use your shell tool's background option (for example `run_in_background`), or a command that turns asynchronous after a short wait. When that option has a time limit setting, set the longest limit the tool accepts. Then end your turn.
  - Your harness wakes you when `wait` ends. Never sleep, poll, or read a file in place of `wait`.
  - `wait` prints notes and then one status line. Print the notes exactly, as one block, with nothing added. The notes are Markdown and plain lines: print them as plain message text, never inside a code fence. What each status means is in `<SKILL_DIR>/references/capcom/run.md`.
  - Never run `AUTOPILOT drive`, and never run a script that starts a worker. Only the driver does.
- **The state file holds every value** (Rule 18). `STATE` below means `python3 -I <SKILL_DIR>/scripts/state.py --file <RUN_DIR>/state.json`.
  - You write the state file only while no driver runs: during intake, and in the one case "Resume a run" names. Use `STATE set KEY=value`, with each `KEY=value` as one argument.
  - While a driver runs, never write it: use `AUTOPILOT` instead. You may read it at any time with `STATE get KEY` or `STATE show`.
  - After intake, the driver records where the run is (`STEP`) and what it waits for (`WAITING_ON`). You set neither.
- **Observation deck.** `DECK` means `python3 -I <SKILL_DIR>/animation/play.py`. The deck shows the run as a live animation in the user's browser. It only reads `<RUN_DIR>/progress.log`, and nothing in the run depends on it.
  - At intake, as soon as `RUN_DIR` is in the state file, and again each time you resume a run, run `DECK --link <RUN_DIR>` (on Antigravity: `DECK --link <RUN_DIR> --pill`, which links to the plugin's side pane when Antigravity has it open). Print the one line it prints, exactly as it prints it (a Markdown link named "Observation deck").
  - Start nothing else for it. `AUTOPILOT start` runs `DECK --deck <RUN_DIR>` itself, so you never do.
  - If `DECK --link` exits other than 0, or prints anything but one line starting `[Observation deck](`, print nothing and go on. The run never waits on the deck.
- **The session's harness.** `roles.py` and `switch.py apply` find the harness this session runs in themselves (`python3 -I <SKILL_DIR>/scripts/harnesses.py session` prints it and why). If one of them prints `UNKNOWN session ?`, it could not: run that command again, and every later `roles.py` and `switch.py apply` command of this session, with `--session-harness <the harness you are running in>`.
- **You never write or build spec text.** The driver builds every worker's spec from the templates in `<SKILL_DIR>/references/templates/`. Never edit a template.
- **You never retype a worker's message.** The driver saves every worker's response and question to files. Only the user's own words are written by hand.
- **File names.** All paths you pass to a command are absolute.
  - The answer to a relay is `<RELAY_DIR>/<NNN>-from-user.md`, with the number of the `<NNN>-to-user.md` it answers.
  - A user message that answers nothing is `<RELAY_DIR>/message-<n>.md`, where `<n>` is the first number from 1 that no file there has.
- **Fixed prompts:** some places stop with a fixed prompt and list the replies they accept. While one is open, a user message that isn't one of those replies and doesn't start with `capcom:` gets the same prompt again, followed by "Reply with exactly one of: <the accepted replies>." Don't send it to the Flight Director.
- **What you print** (Rule 14): relays (Rule 5; one ending in a choice block is a dialog, never printed text), the fixed lines these files give, the note lines `wait` prints, exactly as it prints them, the files and lines a status or a command's row tells you to show, the one line `DECK --link` prints, the notes of `AUTOPILOT status` for `capcom: status`, and, while landing, `touchdown`'s announcement line and its options menu as that skill words them, with the output of `merge-local.sh`. Nothing else; never summarize, reword, or comment on a relay or a note.
- **Tell the user when the run needs them.** Whenever you end a turn waiting on the user (a relay, a fixed prompt, a landing choice, a pause) and one of your tools sends the user a notification (a push or desktop notification), send one: "<TOPIC>: the run is waiting for you." Never otherwise.
- **Let the user open the run's documents.** The docs worktree is outside the user's checkout. Relays that ask for a review end with a `DOCS:` block of links into it. Before you show the first such relay in this session, if one of your tools gives the user's app access to a folder outside your working directory (a directory-access request), use it once for `<DOCS_WORKTREE>`. Skip this when this session has done it already, or when you have no such tool.
- **The mission log** (`<RUN_DIR>/mission-log.md`) is written by the driver. You never append to it.
- **Progress.** Everything that happens goes to `<RUN_DIR>/progress.log`, and each worker's full log to `<RUN_DIR>/logs/`. The notes of `wait` are all you pass on from them. Never read a worker's log or output.

## Steps

Each step is in its own file under `<SKILL_DIR>/references/capcom/`. Read a step's file in full when you enter that step, before acting on any line of it. After a context compaction, re-read this file and then "Resume a run".

| Step | File | Entered |
| --- | --- | --- |
| Setup | `capcom/setup.md` | a new run, before intake (the mission skill's "Start here") |
| 1 Intake | `capcom/step-1-intake.md` | a new run, after Setup; `launch-plan` uses most of it |
| Follow the run | `capcom/run.md` | the end of intake (or `launch-plan` Step 4), and every time a run carries on |
| Landing and the report | `capcom/landing.md` | `wait` ends with `LANDING` or `DONE` |
| Resume a run | `capcom/resume.md` | the user asks to continue a run, or after a context compaction |
| Switch picks | `capcom/switch.md` | `wait` ends with `SWITCH`, the user sends `capcom: switch` or asks for other picks when continuing a run, or the check in "Resume a run" no longer allows a pick |

The driver does everything between intake and landing: the design phase, setting up execution, the task loop, the final checks, and what follows the landing. `<SKILL_DIR>/references/driver.md` describes it for a human reader. You do not need it.

## Messages

A user message **starting with `capcom:`** is for you. Do what its row says:

| Message | What you do |
| --- | --- |
| `capcom: status` | Run `AUTOPILOT status`, and print its notes exactly: every line before its last line, `STATUS`, which you do not print. |
| `capcom: pause` | Run `AUTOPILOT pause`. On `STOPPED <pid>` or `IDLE`, say exactly "Paused. Say \"capcom: switch\" to change the picks, or \"continue my mission run for <TOPIC>\" to carry on." and end your turn. A `wait` you had running then ends: print its notes, and do nothing more for its status, not even `STOPPED pending`. On an `ERROR` line, show it exactly and stop. |
| `capcom: stop` | Run `AUTOPILOT stop`. Act on its last line as "What the other commands print" in `capcom/run.md` says. After `STARTED <pid>` or `RUNNING <pid>`, run `AUTOPILOT wait` in the background. |
| `capcom: switch ...` | Run "Switch picks" (`capcom/switch.md`). The picks it names (for example `capcom: switch the crew to <pair>`) are taken by its item 3. |
| `capcom: use the fallback` | Run `AUTOPILOT fallback`. Act on its last line as "What the other commands print" in `capcom/run.md` says. After `STARTED <pid>` or `RUNNING <pid>`, run `AUTOPILOT wait` in the background. |
| `capcom: continue after limits` | Run `AUTOPILOT after-limit continue`. On `QUEUED`, say exactly "After a usage limit, this run will now carry on by itself." |
| `capcom: stop after limits` | Run `AUTOPILOT after-limit stop`. On `QUEUED`, say exactly "After a usage limit, this run will now stop once the interrupted step is finished." |
| anything else | Say exactly "I only understand: status, use the fallback, pause, switch, stop, continue after limits, stop after limits." and change nothing. This includes a request to change a `.meta` or to change a pick any other way. |

**Any other message** goes by what is open. Run `AUTOPILOT status` and read its `OPEN` note: `OPEN RELAY`, `OPEN PROMPT`, `OPEN LANDING` or `OPEN none`. What is open is read from there only, never from your memory or the state file. Do not print these notes.

- **A `RELAY` is open:** the message is the answer. Write it, exactly as typed, to `<RELAY_DIR>/<NNN>-from-user.md`. Run `AUTOPILOT reply --file <that file>`, then `AUTOPILOT wait` in the background.
- **A `PROMPT` is open:** the `PROMPT` row of `capcom/run.md` applies.
- **A `LANDING` is open:** the message belongs to the landing you are carrying out (`capcom/landing.md`).
- **Nothing is open:** it is a user message for the Flight Director. Write it, exactly as typed, to `<RELAY_DIR>/message-<n>.md`. Run `AUTOPILOT message --file <that file>`. On `QUEUED`, say nothing: the driver sends it before the Flight Director's next design job or the next task, or when it next starts. `message` never starts a driver. On `REJECTED <why>`, show the line exactly.

A fixed prompt of intake (before any driver runs) is not in these notes. Follow "Fixed prompts" in "How you work" for it.

## State keys

| Keys | Meaning | Who sets them |
| --- | --- | --- |
| `SKILL_DIR`, `ROLES_FILE`, `SETUP_CATALOG`, `DATE`, `TOPIC`, `REQUIREMENTS_SOURCE`, `JIRA_KEY`, `REQUIREMENTS_FILE`, `MISSION_NOTES`, `SAFETY_REQUESTED`, `RUN_MODE`, plus optional harness binary overrides (e.g., `AGY`) | From Setup and the request. `RUN_MODE` is `launch-plan` there, else `full` when unset | You, at intake |
| `REPOS`, `WORKSPACE_DIR` (multi-repo), `MAIN_CHECKOUT` (single-repo), `DEFAULT_BRANCH`, `CURRENT_BRANCH` (single-repo), `BASE_BRANCH`, `START_SHA`, `START_HOW`, and per-repo `REPO_PATH_<k>`, `DEFAULT_BRANCH_<k>`, `BASE_BRANCH_<k>`, `START_SHA_<k>`, `START_HOW_<k>` | The repo or repos | You, at intake |
| `DOCS_WORKTREE`, `DOCS_DIR`, `RUN_DIR`, `RELAY_DIR`, and per-repo `DOCS_WT_<k>` | The docs worktree or workspace | You, at intake |
| `PHASE=design`, `FIRST_JOB`, `FIRST_JOB_INPUT`, `AFTER_LIMIT` (only when asked for), `STEP="1 probe"` | Where the driver begins | You, at intake; the driver changes `PHASE` and `STEP` after that |
| `ROLE_DIRECTOR`, `ROLE_SAFETY`, `ROLE_CREW`, `CREW_TOP`, `CATALOG` | The picks, the Crew model's highest effort, and the catalog. Read them; never set them | `roles.py to-state` at intake, then only `switch.py apply` ("Switch picks") |
| `STEP`, `FEATURE_BRANCH`, `PR_TARGET`, `LAST_MERGED`, `INITIAL_BASE_SHA`, and per-repo `FEATURE_BRANCH_<k>`, `PR_TARGET_<k>`, `LAST_MERGED_<k>`, `INITIAL_BASE_SHA_<k>` | Where the run is, and what landing needs. Read them; never set them | The driver and its scripts |
| Every other key | The driver's and its scripts' own state; `references/driver.md` and their docstrings list them. Read them for status; never set them | The driver and its scripts |

## Rationalizations that break the run

| Thought | Reality |
| --- | --- |
| "The user is in a hurry, and the missing skill isn't needed for this story; I'll start anyway." | Rule 21. Show the `MISSING` lines exactly and stop. The run uses every role's requirements. |
| "The remembered model is gone, but this one is basically the same, and the user said I can choose." | Setup item 2. A selection with a pick this session can't use isn't offered, and you never rebuild one: "new" shows the menus. Only a row the user picks counts. |
| "It launched fine yesterday; skip the test launch to make the deadline." | Rule 21. A failed test launch (`FATAL`) stops the run. Show the file. |
| "The user wants a different Flight Director mid-run; it's one state key, and they asked." | Rule 3. Run "Switch picks" (`capcom/switch.md`): `switch.py apply` changes the key and everything that depends on it. Never `STATE set` a pick. |
| "The user asked for another Crew model in passing; I'll switch it while the run goes on." | Rule 3. A pick changes only while nothing runs, through "Switch picks", which pauses the driver first. |
| "The user, who pays for the run, says `capcom: use a stronger model for the reviews`." | Rule 3. Give the fixed reply for `capcom:` messages, and change no `.meta`, key or pair. |
| "I'll pick a different reviewer model myself." | Rule 3. Reviewers are the Flight Director's choice in `.meta`, checked by `validate_meta.py` against the catalog and the picks. |
| "I'll type `--model` and `--effort` or call the worker CLI myself." | Rules 2 and 3. The driver starts every worker, with the launch style its test launch proved. |
| "`roles.py to-state` failed, but the picks passed at setup; I'll carry on." | Rule 21. Any failed check in the Capsule Communicator stops the run. Show its output exactly. |
| "The user said \"resume\" at intake; I'll ignore the old picks and keep going." | A run keeps its picks until the user asks to switch them. Run "Continue a run" item 3 with the old run's state file. |
| "The Flight Director's question is long; I'll summarize it for the user." | Rule 5. Character for character, nothing added. |
| "The user's reply is clearly meant for me, not the Flight Director." | Rule 5. Only a message starting with `capcom:` is for you. |
| "A skill says to dispatch a subagent; I'll use `invoke_subagent` or `Agent`." | Rule 1. Workers are headless CLI processes that the driver starts. |
| "My own subagent tool would do this review in 30 seconds." | Rule 1. Reviewers are headless CLI workers that the driver starts. |
| "It's a one-character fix; I'll make it." | Rule 4. Only a worker changes code. |
| "I'll read the diff to confirm the worker only changed what I asked." | Rule 4. That's a review. The driver checks the tree. |
| "The feature branch moved; rebasing the impl branch is safe." | Rule 13. Only `merge-task.sh` moves the feature branch, and the driver runs it. |
| "I remember the step and the picks; the summary says so." | Rule 18. `STATE get` them. Memory and summaries are not sources. |
| "To merge, I'll check out the feature branch in the main checkout." | Rule 13. Never check out a branch there. A local merge at the end is `merge-local.sh` only. |
| "Nothing seems to happen; I'll start the driver or a loop script by hand to speed things up." | Rules 2 and 20. Only one thing runs a run: the driver, started by `AUTOPILOT start` where these files say so. A loop script run by hand competes with it for the run. Follow the run with `AUTOPILOT wait`. |
| "`wait` said `CRASHED`; I'll read the driver's log, work out what broke, and fix it." | Follow the `CRASHED` row: `AUTOPILOT start`, then `AUTOPILOT wait`, saying nothing. The driver counts crashes itself and asks the user when it has to. |
| "`wait` said `TAKEN_OVER`; I'll run `AUTOPILOT attach` and keep following the run." | The user continued it in another session. Say the `TAKEN_OVER` line and start no `wait`. Only the user's "continue" runs `attach`. |
| "My old `wait` said `TAKEN_OVER` right after my own `attach`; another session has the run, so I'll say so and stop." | It is your own earlier `wait` ending. Print nothing and do nothing for it. Keep following the run with the `wait` you started after the attach. |
| "My harness will tell me when something happens; I don't need to start `wait` again." | Only `wait` tells you. After 10 minutes with no `wait` listening, the driver starts nothing new. |
| "`wait` printed five lines; I'll tell the user what they mean in a sentence." | "What you print". Print the lines exactly, as one block, with nothing added. |
| "The target branch moved; I'll rebase the feature branch so the PR is clean." | Rule 13. Show the fixed prompt the driver wrote, and take only its words. |
| "The user's deadline justifies skipping a gate." | Never. Keep the gates. The user can ask `capcom: status`; anything more they need to hear comes from the Flight Director. |
| "The user said 'just rebase it'; that's authorization." | Rule 13. At a fixed prompt, only its listed replies count. Show the prompt again. |
