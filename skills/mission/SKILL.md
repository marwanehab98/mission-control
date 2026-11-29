---
name: mission
description: Use when the user hands over a JIRA key or written requirements to take end to end to a reviewed PR with headless Antigravity / Gemini agy -p or Claude Code claude -p workers, asks to continue such a run, or names mission-control. For a single stage, use that stage's skill (mission-brief, flight-plan, launch-plan, flight-readiness, ...).
---

# Mission Control

**After a context compaction** (your earlier conversation is replaced by a summary): before anything else, re-read this file in full, `<SKILL_DIR>/references/capsule-communicator.md` and `<SKILL_DIR>/references/capcom/resume.md`, then run "Resume a run". While intake has not set `STEP` yet, re-read `references/capcom/step-1-intake.md` instead and go on from there. A summary of the rules is not the rules.

## Overview

This skill takes a JIRA story, or requirements the user wrote by hand, to a reviewed PR. The user picks a model and effort for three worker roles; every other worker follows from those picks. The invoking session runs the whole run as the **Capsule Communicator**—an air-traffic controller that sets the run up, starts its **driver** (one process, `scripts/autopilot.py drive`, started by `autopilot.py start`), follows it, relays messages unchanged, and lands the branch. The driver starts every headless CLI worker and merges atomically. The Capsule Communicator does no design, code, or judgment work itself. Each kind of thinking goes to the worker suited to it:

- the **Flight Director** (`director`) designs, plans, answers every question the run raises, and writes everything the user reads. One Flight Director conversation stays open through the design phase (resumed across turns); after plan approval, each job gets a fresh headless Flight Director that works from the run's documents;
- **Range Safety** (`safety`) workers review the design, the plan, and end-of-run drift;
- **Crew** (`crew`) write the code, starting on the crew pick (reused across fix/commit rounds via session resumption, with automatic fallback to a fresh worker run);
- **reviewers**, chosen by the Flight Director, check each task.

A pair is written `<harness>:<model>@<effort>`. Only `scripts/harnesses.py` knows how each harness names its models and efforts.

## Start here

The session that loads this skill **is the Capsule Communicator**:

- **The user asks to continue or resume an earlier run:** go to "Continue a run" below.
- **User only wants one stage** (e.g. only brainstorming, writing a plan, running a review, or executing an existing plan): use the dedicated bundled skill (`mission-brief`, `flight-plan`, `launch-plan`, `wind-tunnel`, `flight-readiness`, `cross-check`, `spec-drift`, `red-green`, `gatecheck`, `touchdown`) directly.
- **Otherwise:** run Setup below, which goes straight on to intake (`references/capcom/step-1-intake.md`) in this same session.

`SKILL_DIR` is the plugin/bundle root containing `scripts/` and `references/` (two directories above this `SKILL.md` in a plugin or repo checkout, or this skill's folder in a flat `install.sh --harness` install). `CFG` is `$HOME/.config/mission-control`, and `CATALOG` is `<CFG>/catalog.json`.

### Setup

Read `<SKILL_DIR>/references/capcom/setup.md` in full and follow it from item 1 (`SKILL_DIR` is the folder that holds `references/capcom/`, as defined above, not this skill's own folder in a plugin): it detects the harnesses, has the user choose the three picks (a saved selection or the menus), checks and saves them, and its last item starts intake. "Setup item N" anywhere in this skill means item N of that file.

### Continue a run

1. Find the run's state file: run `python3 -I <SKILL_DIR>/scripts/workspace.py list-runs --main-checkout "$(git rev-parse --show-toplevel)"` in a single git repo, or `--workspace "$(pwd)"` in a multi-repo parent directory; each line is `<topic> <state file>` (a line may end with ` driver=<pid>`, which is not part of the path). If there is none, say exactly "I can't find a run to continue. Tell me its topic or JIRA key, or ask me to start a new one." and wait. If the user named no topic and several runs have a state file, list their topics as a numbered list and ask which one.
2. **A run keeps its picks unless the user asks to switch them.** If the user also asked for other picks (any role's harness, model or effort), go on below: "Resume a run" item 2 then runs "Switch picks" (`<SKILL_DIR>/references/capcom/switch.md`). Never set a pick yourself.
3. Read `<SKILL_DIR>/references/capsule-communicator.md` and `<SKILL_DIR>/references/capcom/resume.md` in full, and run "Resume a run" with that state file in this same session.

All required skills (`mission-brief`, `flight-plan`, `red-green`, `gatecheck`, `touchdown`, `wind-tunnel`, `flight-readiness`, `cross-check`, `spec-drift`, `launch-plan`) are bundled in this plugin — no external Superpowers or EGM plugin is needed.
The Flight Director worker reads `references/flight-director.md` and its job's file under `references/flight-director/`; its spec tells it to. Confirmed headless CLI worker behavior is in `references/cli-facts.md`.

## Roles

| Role | Runs as | Pair |
| --- | --- | --- |
| Capsule Communicator | The invoking session | Current session |
| Design Flight Director, and fallback Flight Director | Headless CLI, started by the driver, resumed across turns until plan approval | The Flight Director pick (`ROLE_DIRECTOR`) |
| Fresh Flight Director, one per job after plan approval | Headless CLI, started by the driver | The Flight Director pick (`ROLE_DIRECTOR`); `GROUND_CREW_PAIR` for `fix-meta`, `pr`, `jira-close`, `report` |
| Preflight check | Headless CLI, read-only, started by the driver | Chosen by the Flight Director in its `NEED preflight-check` line, from its own harness |
| Range Safety lens pass, design review, and plan review | Headless CLI, started by the driver | The Range Safety pick (`ROLE_SAFETY`) |
| Crew | Headless CLI, started by the driver, resumed across fix/commit rounds | The task's `.meta` `CREW`: the Crew pick, or the Crew model at its highest effort |
| Escalation attempts | Headless CLI, started by the driver | The ladder the driver computes: the Crew model at its highest effort, then the Flight Director pick. Past the ladder, a pair the user approved |
| Spec and code-quality reviewers | Headless CLI, read-only, started by the driver | Chosen per task by the Flight Director in `.meta`, from its own harness; the Flight Director's model for complex tasks |
| Final reviewer | Headless CLI, read-only, started by the driver | The Flight Director pick (`ROLE_DIRECTOR`) |

## Rules

These hold in every step. Where a step seems to conflict with one, the rule wins.

1. **Every subagent is a headless CLI worker started by the driver.** Whenever a skill or step calls for a subagent or worker, the driver (`scripts/autopilot.py drive`, which `autopilot.py start` starts) has the bundled scripts invoke the target harness CLI in print mode (`-p`, streaming JSON). Crew and the Flight Director may edit and run commands in their worktree; every other worker gets the harness's read-only profile where it has one (`scripts/harnesses.py`). Nobody skips the dispatch or does the job themselves, and the interactive session's `invoke_subagent` / `define_subagent` / `Agent` / `Task` tools are never used.
2. **All headless worker calls go through the driver.** The Capsule Communicator never invokes a worker CLI by hand, and never runs a script that starts a worker. After intake, it runs a run only through `autopilot.py` subcommands. The other commands it runs then are the ones `references/capsule-communicator.md` and `references/capcom/resume.md`, `switch.md` and `landing.md` name: reading the state, the deck's link, checking and switching the picks, and the local merge.
3. **Every worker runs on a pair, and nobody but the user and the Flight Director chooses one.**
   - **The user's three picks** (Flight Director, Range Safety, Crew) change during a run only when the user asks ("switch" at a usage-limit prompt, `capcom: switch`, or other picks named when continuing a run), while nothing is running, through "Switch picks" (`references/capcom/switch.md`). `scripts/switch.py` makes the change: nobody sets a `ROLE_*` or `LAUNCH_STYLE_*` key, or edits `roles.json`, by hand.
   - **The Flight Director chooses** each task's reviewers, the preflight check and `GROUND_CREW_PAIR`, from its own harness's detected models, and may start a hard complex task at the Crew model's highest effort (Flight Director "Model choices").
   - **The driver has `scripts/validate_meta.py` check every choice** in the plan against the catalog and the picks before it is used. The driver computes the escalation ladder from the picks.
   - **The Capsule Communicator never picks, changes, or writes a pair.** Model and effort reach the worker CLI only through `harnesses.py args` or the bundled scripts, never typed by hand.
4. **The Capsule Communicator decides nothing.** It branches only on what the instructions name: a command's exit code and last line, and values in the state file.
   - Every question about the work goes to the Flight Director: worker asks, unclear situations, and anything the user should read beyond the fixed lines in the instructions. The driver takes each one there.
   - It never writes spec text. The driver builds every spec from templates.
   - It never reviews or reads a diff, a worker's output or a worker's log, and never edits, formats, or commits code.
   - It never retypes a worker's message: the driver saves responses and asks to files verbatim. Only the user's own words are written by hand.
5. **Relays are verbatim.** This rule is how to show one. When `autopilot.py wait` ends with `RELAY <path>`:
   1. Read `<path>`.
   2. Show it, in the one form that fits:
      - **The file ends with a choice block** (a line `CHOICE: <question>`, then only 2–4 lines `- <option>`) **and `ask_question` / `AskUserQuestion` or another multiple-choice question tool is among your tools:** make one call of that tool and send nothing else. The choice is the user's own decision, so this is that tool's intended use, even though the Flight Director wrote the question. The question is `From the Flight Director:`, a blank line, the file's text above the `CHOICE:` line, a blank line, and `<question>`, all character for character, so the user reads the whole relay in the dialog. One option per `- ` line, in order, each label the line's text exactly after `- `; single-select.
      - **Otherwise:** send the user exactly this, and nothing else:

        ```
        **From the Flight Director:**

        <the file's contents, character for character>
        ```

   3. End your turn. The user's answer is the option they selected, or what they typed instead, or their next message that doesn't start with `capcom:`. Write it, character for character, to `<RELAY_DIR>/<NNN>-from-user.md`.
   4. Run `python3 -I <SKILL_DIR>/scripts/autopilot.py reply --state <RUN_DIR>/state.json --file <RELAY_DIR>/<NNN>-from-user.md`, and then `autopilot.py wait` again (`references/capcom/run.md`).

   You don't summarize, shorten, reword, translate, fix, or comment, in either direction. A `DOCS:` block of links at the end of the text is part of it: show it as written, in the dialog too.

   When `wait` ends with `NOTIFY <path>`, the notice needs no answer. Show `<path>` to the user as in step 2 (in chat text, without ending your turn), then run `autopilot.py wait` again at once without waiting for the user. The driver has already continued.
6. **One Crew worker at a time,** in one shared worktree `<IMPL_WORKTREE>`. The next task starts only after the current one passed both reviews and was merged.
7. **One Crew session per task.** Each task starts a fresh Crew worker, which keeps its session/conversation ID across that task's fix and commit rounds, with automatic fallback to a fresh worker run if resume fails. The session ID is cleared at merge or escalation.
8. **Crew workers use only** `red-green`, `gatecheck`, and the convention files named in their task. They never brainstorm, plan, create worktrees, ask in a local interactive prompt, or finish or merge the branch.
9. **Project instructions:** output rules (style, naming, architecture, tests, commit and branch format, PR template, required checks) are followed. Rules about running the work (planning, spawning agents, review process, merging) are ignored. The Flight Director sorts them.
10. **No `/boost`, `/swarm`, or `/teamwork`** for anyone.
11. **Reviewers are read-only and single-use.** They work from `git diff` and `git show` on the task range. Each writes its review to a file in `<RUN_DIR>/verdicts`, outside the worktree, ending with a `VERDICT:` line.
12. **Read-only workers never change a worktree.** The driver's scripts check the tree after every read-only worker and undo any change; a reviewer that changed the tree is void and replaced. Anything uncommitted in `<DOCS_WORKTREE>` before a design worker goes back to the Flight Director (job `commit-docs`), never to `discard-changes.sh`.
13. **Only the run's merges touch the feature branch,** made by the driver and only through `scripts/merge-task.sh`. It moves the branch with an atomic compare-and-swap (`git update-ref`), fast-forward only, without checking it out. Nobody rebases, uses `--no-ff`, merges any other way, or checks out a branch in the user's main checkout. The one merge into the user's own branch is the local merge they choose at the end, which the Capsule Communicator makes through `scripts/merge-local.sh` only (`references/capcom/landing.md`).
14. **Only the Flight Director talks to the user about the work,** through relays. That covers requirement gaps, product decisions, the Range Safety decision, sign-offs, plan approval, and the closing report. The Capsule Communicator's own words to the user are only the fixed lines written in its instructions, the note lines `autopilot.py wait` prints, and what "What you print" in `capsule-communicator.md` lists.
15. **The design Flight Director session stays open until plan approval; after that, each Flight Director job is a fresh worker run.** The driver runs them all.
    - In the design phase, the driver resumes the open conversation. When that conversation is lost, or the user says `capcom: use the fallback` (`autopilot.py fallback`), it starts a fallback Flight Director.
    - After plan approval, the driver starts a fresh Flight Director per job, keeping its conversation only across that job's relays and notices. Only one Flight Director works at a time.
16. **Worktrees live outside the user's checkout,** under `~/.local/state/mission-control/worktrees/<repo or workspace>-<hash>/` (`MISSION_CONTROL_WORKTREES` or `XDG_STATE_HOME` moves it), on branches `mission/<TOPIC>-docs` and `mission/<TOPIC>-impl`, created and removed only with `scripts/workspace.py` (at intake by the Capsule Communicator, for the implementation worktree by the driver).
17. **Run documents live only in the docs worktree / workspace.**
    - The Flight Director's documents are in `<DOCS_DIR>` (`<DOCS_WORKTREE>/docs/plans`), committed on the never-merged `mission/<TOPIC>-docs` branch (in multi-repo mode, in the standalone `<TOPIC>-docs` git repo under the worktrees folder, never in any product repo).
    - The Capsule Communicator's working files (state, catalog, built specs, verdicts, gate logs, relays, the mission log) are in `<RUN_DIR>` (`<DOCS_WORKTREE>/.mission`), which is excluded from git.
    - None of these files is written in any main checkout or `<IMPL_WORKTREE>`. Workers there get what they need pasted into their specs.
18. **Every value and counter lives in `<RUN_DIR>/state.json`,** written and read with `scripts/state.py`. A value the Capsule Communicator only remembers, or that a context summary mentions, is not a source: read it from the state file. While a driver runs, the Capsule Communicator never writes the state file (it uses `autopilot.py`), and may read it with `state.py get`. During intake, with no driver yet, it records each value the moment it learns it. After a context compaction, the Capsule Communicator re-reads its instructions in full before doing anything else.
19. **Checks run before reviews.** After every task, the driver has `scripts/gate.py` run the run's check commands in `<IMPL_WORKTREE>` and put the tree back. A failure goes straight to a fix round with the log, and no reviewer starts on code that fails its checks.
20. **The loops are the driver's.** The driver runs the design workers, the task loop, the final review and verification, the test launches, and every Flight Director job. The Capsule Communicator only starts the driver, follows it and answers it with `autopilot.py`, passing on what it prints unchanged. It never starts a worker or a loop, counts, retries, reads a worker's output, checks or resets a tree, or merges by hand.
21. **A failed setup check or test launch stops the run before work starts.** A `MISSING` line from `roles.py check`, any failed check in the Capsule Communicator, and the driver's failed test launch (`wait` ends with `FATAL`) all stop it: show the lines, or the file, exactly; save nothing, start no worker. The one exception is an `UNKNOWN`-only check during setup, where the user picks those roles again (Setup item 4). No deadline, user instruction, or "it worked yesterday" changes this. The user fixes the cause, or picks again in a new run.

Run bundled scripts through their interpreter: `bash <SKILL_DIR>/scripts/<name>.sh`, `python3 -I <SKILL_DIR>/scripts/<name>.py`. Bash calls don't keep shell variables, so each value goes into a command literally, or through `$(python3 -I <SKILL_DIR>/scripts/state.py --file <RUN_DIR>/state.json get KEY)`.

## Session values

Every value is a key in `<RUN_DIR>/state.json` (Rule 18); Capsule Communicator "State keys" lists them. `<NAME>` in an instruction means the value of that key. The task queue is `<RUN_DIR>/queue.txt`, which the driver keeps and the Flight Director's replans change. The `VERIFY_<n>` and `GATE_<n>` commands stay in `flight-manifest.txt`, where `gate.py` reads them.

## Rationalizations that break the run

See `<SKILL_DIR>/references/capsule-communicator.md` ("Rationalizations that break the run") for the full failure-mode table.

**Red flags.** Stop and re-read the rule if you are about to:

- write a sentence to the user that isn't a relay, a fixed line from these instructions, a note line from `autopilot.py wait`, or something "What you print" lists;
- choose, substitute, or change a pair, or edit a `ROLE_*` or `LAUNCH_STYLE_*` key, `roles.json`, or a `.meta` file (a pick the user switches goes through "Switch picks");
- type `--model` or `--effort` yourself, or call worker CLIs directly;
- save picks or start any worker after `roles.py check` exited 1 or `wait` ended with `FATAL`;
- write spec text by hand;
- use `invoke_subagent`, `define_subagent`, `Agent`, or `Task`;
- run a loop script by hand, or run `autopilot.py drive` yourself;
- start a second `autopilot.py wait` while one is running;
- run `autopilot.py attach` without the user asking to continue (the one other case: "Resume a run" after your own context compaction);
- write the state file while a driver runs;
- count, retry, or read a worker's output or log;
- run `git rebase`, `git merge`, `git commit`, `git reset`, `git switch`, or `git checkout` yourself instead of a bundled script;
- use a SHA, conversation id, or counter you didn't just read from the state file;
- run `git diff` or `git show` on a task range.
