# The driver: what it does at each station

Part of mission-control. The driver (`scripts/driver.py`) is the one long-lived process that carries a run from one stop to the next; `scripts/stations.py` holds what it does at each station and where every status line goes. This file describes them for a human reader, in the order a run goes through them. Where it and the code differ, the code is wrong or this file is out of date: fix one of them.

The session never runs a loop script or `run_director.py` itself. It reads what the driver writes to the run folder's outbox (`autopilot.py wait`) and answers with `autopilot.py reply`. It lands the branch itself when the driver asks it to (`LANDING`): the driver never runs `touchdown`, `git push`, `gh` or `merge-local.sh`.

## When a driver starts

`autopilot.py start` starts the driver as a process of its own (`autopilot.py drive`, its output in `<RUN_DIR>/logs/driver.log`) and the run's observation deck, unless one already serves the run. The driver holds the run's lock for its whole life. In order, it:

1. checks the settings (`LISTEN_GRACE`, `WAIT_HOLD`, `USAGE_WAIT_MAX`, `USAGE_RESET_MARGIN`, `OVERLOAD_RETRY_SECONDS`); a bad one is `ERROR BAD_SETTING`;
2. adds 1 to `DRIVER_CRASHES` when `driver.json` still says `running`: the driver before it ended without saying why;
3. adopts a 1.6.0 run (below);
4. records the conversation of a worker that did not settle where it is resumed from. A pause or a kill leaves it in `WORKER_CONV`. Every new worker's start clears `WORKER_CONV` and `WORKER_TAG`. A new worker may start before the interrupted work goes on: a test launch (rule 2 of "Where the run is", or the task loop's after a switch of picks) or a waiting message's job (rule 11). So the driver does this before any worker starts. A key that already holds a conversation stays as it is:
   - `IMPL_CONVERSATION_ID_<id>`, when the current task `<id>` is in its implement or fix round and `WORKER_TAG` is the round's tag, or that tag with `-resume`;
   - `DIRECTOR_CONVERSATION_ID`, when `STEP` is `2 design`, `WORKER_TAG` starts with `director-` and `ROLE_DIRECTOR` is `DIRECTOR_PAIR`. A conversation of another pick is left out, because `switch.py` drops it.
5. records itself in `driver.json` and reads the inbox;
6. when `DRIVER_CRASHES` has reached 2, no question waits and no stop was asked for (a `stop` read at this start goes straight to the report, rule 1), asks its own prompt `crash` instead of running on: "The run's driver stopped unexpectedly twice in a row, so it was not started a third time. Its log is <log>. If this follows every start, your harness may be stopping background processes. Reply "retry" to start it again, or "stop" to end the run." `retry` sets `DRIVER_CRASHES=0` and carries on; `stop` goes to the report.

When it stops, it records why in `driver.json`: `needs-user` (it asked the user something, or a question is still unanswered), `done`, `paused` (a signal; its worker is stopped first), `unattended`, `limit`, `error` or `fatal`.

While it runs, `driver.json` says `running`, and `previous_reason` is the reason the driver before this one stopped with, or empty when it died without one. The hand-over note and the resume message take why the round stopped from it.

## Where the run is

Every time a station returns, the driver reads the inbox and then does the first of these that holds:

1. A stop was asked for: the report station.
2. `SWITCH_PROBE` is `yes` (`switch.py apply` changed the picks): test-launch the picks (`probe` set `step1`) before any other worker. On `PROBED` the key is cleared. A failed launch is `FATAL`, with the failure file's contents and the line "The test launch of <pair> failed. Say "capcom: switch" to pick again, or "capcom: stop" to end the run.", and the key stays set. Otherwise, while `RESUME_PROBE_OWED` is `yes`: test-launch the `resume` set with `--if-changed`, which launches nothing when the harness versions are unchanged and every pair has a launch style, and carry on. A failed launch there is `FATAL` with the intake line (below). This launch is part of starting up: it does not count as a settled step, so a driver killed soon after every start is still caught by its second crash. A test launch of this rule that met a usage limit and waited it out ("Usage limits") has the driver try the rules again.
   - A start that reads an `attach` item, or adopts a 1.6.0 run (a state without `STATE_VERSION`), sets `RESUME_PROBE_OWED=yes`, in the same write that records the item as read or the run as adopted. Only `PROBED` from this test launch clears it, so a driver that stops or dies first leaves the launch to any later start, with or without an `attach` item. An `attach` read while the driver runs sets nothing: its pairs already launch under the harness versions it started with.
   - The `resume` test launch is put off while a limited call is still to be made: `USAGE_WAIT_UNTIL` is set, `LIMIT_RETRY` is `launch`, the driver's usage prompt has no answer handed on (`DRIVER_PROMPT` is `usage`), or `OPEN_USAGE_PROMPT` is `yes`. So it neither starts before that call's retry nor takes its place as `USAGE_RETRY_CALL`. It is made the next time the driver looks where the run is with none of these. After the retry it comes before the next worker: row 5 of "Before a worker starts" holds that worker back, the loop call ends there, this launch is made, and the station runs the loop again, which carries on from where it stopped, as after a crash there. Before a call that must not be held back, the launch is made first (below that table). With the switch off, or with nobody listening, the run stops after the retry instead (rows 3 and 4), and a later start makes the launch here.
   - A usage limit at the `resume` test launch is retried by the same launch: with `--if-changed`, settling no step, and clearing `RESUME_PROBE_OWED` once it returns `PROBED`, so that one `probe.py` call after the wait pays what the run owes.
3. A `fallback` item was read, the run is in the design phase, no usage wait or usage prompt is under way (`USAGE_WAIT_UNTIL` is unset and `OPEN_USAGE_PROMPT` is not `yes`), and the question that waits, if any, is a relay: start the fallback now, as item 10 does. A relay that waits is taken over. When no inbox item answers it, the driver first writes a `taken-over` inbox item that answers it, while it holds the session commands' lock, so the session no longer sees the relay as open. The relay then counts as answered (`DELIVERED_ANSWER`), the fallback's input names it, and the fallback reads the user's answer from `RELAY_DIR` if there is one. A prompt that waits is answered first, because the third fallback in a row asks one. During a usage wait or a usage prompt the fallback waits too: it would run on the same sign-in and meet the same limit.
4. A question is open and an inbox item answers it: the answer goes to what asked.
   - A relay answered with a file goes back to the Flight Director's conversation (`run_director reply --file`, after `LAST_DIRECTOR_RESULT` is cleared and `WAITING_ON` is `director`). `OPEN_RELAY` stays until that conversation has gone on (a `RESULT`, a `NOTIFY` or its next `RELAY`), so that a fallback for a conversation that never does names the relay. The relay counts as answered (`DELIVERED_ANSWER`) only once that call has returned, before its result is routed. So a reply held back before the Flight Director's worker starts (rows 1 to 4 of "Before a worker starts", or the owed test launch not passed), and one whose driver was paused or killed while that worker ran, is sent again by the next driver, instead of the job being resumed without it.
   - A relay answered by a `taken-over` item hands nothing on: the driver logs "a relay a fallback took over needs no answer" and goes on. A driver comes here only when the one before it was stopped between writing that item and setting `DELIVERED_ANSWER`, and row 3 does not apply at its start.
   - A prompt the driver asked itself goes to that prompt's handler.
   - A prompt a loop asked goes to the loop `STEP` names: the task loop for `run_task ...`, the final checks for `run_finish ...`, with the word as the loop's reply.
   - A `LANDING` answered with `reply --landed` goes to landing, which carries on at item 5.
5. A question is open and nothing answers it: stop with `needs-user`. Nothing is emitted again. This also holds for a question that was open when the picks were switched, even a relay whose conversation a switch of the Flight Director pick dropped: its answer finds no conversation (`LOST`), which is "A failed Flight Director call" below, so the new Flight Director starts only once the user has answered.
6. `OPEN_USAGE_PROMPT` is `yes`: a 1.6.0 run paused at the Flight Director's usage-limit prompt (or the driver's own prompt, left by a `pause` or `switch` there). Ask the driver's usage prompt, "The Flight Director hit its model's usage limit: the limit this run was paused on", whose retry makes the call `LAST_DIRECTOR_OP` and `LAST_DIRECTOR_ARG` record. The key is cleared once the question is out.
7. `OPEN_RELAY` is set and no outbox item carries it (a relay a 1.6.0 session was showing, or one a driver was killed before it showed): emit `RELAY <OPEN_RELAY>` and stop with `needs-user`.
8. `USAGE_WAIT_UNTIL` is set (a usage wait whose driver did not see it out): wait out the rest and retry ("Usage limits"). A driver that starts after that time retries at once.
9. `LAST_DIRECTOR_RESULT` is `RESULT <saved>` and the file exists (a driver stopped between the Flight Director's answer and its routing): clear `OPEN_RELAY` and `WAITING_ON` and route `<saved>` as in "The Flight Director's result". `NOTIFY <path> <saved>`: clear `OPEN_RELAY`, emit `NOTIFY <path>` unless an outbox item already carries it, then `notify-ack`. A `notify-ack` leaves `LAST_DIRECTOR_RESULT` as it is until the Flight Director's response replaces it, so one held back before its worker starts is sent from here by the next start. Otherwise, `LAST_DIRECTOR_OP` is `reply` and its file exists: the retry of a reply that met a usage limit was cut off (its driver paused or killed) before the Flight Director answered; the relay counts as answered already, so make the reply again. A Flight Director call that returns anything but a usage limit or `ERROR NOT_PROBED` clears `LAST_DIRECTOR_OP` and `LAST_DIRECTOR_ARG`.
10. Otherwise, a `fallback` item was read: in the design phase, start a fallback Flight Director ("A failed Flight Director call" below). The request stays recorded until that fallback's own call has returned a status other than `ERROR`, so a driver killed before then, or a call that ends in an error, leaves it to the next one; what the fallback's result leads to afterwards is the run going on, and never starts a second fallback. When this would be the third fallback in a row, the driver asks first, as there. After plan approval it is logged and skipped.
11. A message waits (`PENDING_MESSAGES`) and no Flight Director job is open (`WAITING_ON` is not `director`): send job `user-message` with the first one. Not at `STEP` `2 design`: the design job there has led nowhere yet and the station resumes it or has a fallback resend it; a message sent first would become the job a fallback resends, over and over. Nor while a loop held back for the owed test launch (row 5 of "Before a worker starts") has yet to run again.
12. By `STEP`, the station below. A `STEP` with no station is `ERROR UNROUTED state STEP=<STEP>`.

A route that goes on into the task loop or the final checks (a result the loop asked for, `QUEUE_EMPTY`, `RUN_QUEUE`) hands that call over (`Driver.then`) instead of making it. The driver makes it as soon as everything that led there has returned, before it reads the inbox or looks where the run is again. So however many Flight Director round trips a run takes, its loop calls never pile up on Python's stack.

## Before a worker starts

Before any worker starts, the driver reads the inbox and takes the first of these that holds (`Driver.launch_decision`). A worker already running is never stopped by this.

| Order | Condition | Decision |
| --- | --- | --- |
| 1 | A stop was asked for, and the report is not being written for it | Do not start it. The report station is next. |
| 2 | `LIMIT_RETRY` is `launch`: this is the retry of the step a usage limit interrupted | Start it, whether or not a session is listening. Then set `LIMIT_RETRY=stop` when `AFTER_LIMIT` is `stop` or unset and the report is not being written for a stop, else clear it, and clear `USAGE_STEP`: the limit no longer stops the step once its retry runs (the user's retry, which starts at row 6, clears it too). |
| 3 | `LIMIT_RETRY` is `stop` | Clear the key. Do not start it, and stop with `limit`: continuing the run starts this worker, and the finished step is not done again. While the report is written for a stop, go on to row 4 instead: the key is left over from a retry before the run asked itself to stop, and the limit's stop must not cut the report off. |
| 4 | No session has listened for `LISTEN_GRACE` seconds | Do not start it. Stop with `unattended`. |
| 5 | The test launch the run owes is due (`RESUME_PROBE_OWED` is `yes` and no limited call is still to be made, rule 2), the report is not being written for a stop, and the worker is neither one of the driver's own test launches nor the retry the user asked for at a usage prompt | Do not start it. The loop call ends there; the driver reads the inbox and looks where the run is again, where rule 2 makes the test launch, and the station then runs the loop again, which carries on from where it stopped. |
| 6 | Otherwise | Start it. |

Some calls carry something to their worker, so row 5 never holds back their worker: a loop or design call that takes the Flight Director's answer to a worker's question, and a Flight Director call (a design-phase job held back would go to a fallback instead of its conversation, and a set-up job held back would wait for the set-up to come again and send it again). Where row 5 would hold such a worker back, the driver makes the test launch before the call instead (`stations._owed_launch_first`); where rows 1 to 4 apply, they apply as always. When that launch needed a retry after a usage limit that left `LIMIT_RETRY=stop`, the call is not made, so nothing is handed to a worker that is not to start: where the run is leads to the call again.

What such a call carries is kept when its worker is held back after all (rows 1 to 4, or `ERROR NOT_PROBED`). A loop that took an answer puts its question back with it (`TASK_ASK_ANSWER_<id>`, `DESIGN_ASK_ANSWER`, `FIN_ASK_ANSWER`), and its next call gives the answer to the worker that asked. A `reply` leaves its relay unanswered (rule 4). A `notify-ack` leaves the notice in `LAST_DIRECTOR_RESULT` (rule 9). A set-up job leaves its failure pending (`BASELINE_PENDING`, `META_PENDING`; items 4 and 6 of "Set up execution").

When the run needs the user before another worker starts, that stop comes first: the driver clears `LIMIT_RETRY` before it emits a `RELAY`, `PROMPT` or `LANDING`. A `stop` request read while the report is not yet being written for one clears it too.

## Messages

A message the user sends while no relay is open (`autopilot.py message`) is queued in the inbox; it never starts a driver. The driver reads the inbox when it starts, before each worker starts, each time the design loop, the task loop or the final checks return, and when the task loop is about to start a task. It reaches the Flight Director as job `user-message`, which ends `RESULT: NOTED`; the driver then drops that message, sets `DOCS_MOVED=yes`, and tells the next loop or design call that the docs moved.

A message waits while the task in progress finishes its rounds:

- The task loop asks before it starts a task (`common.yield_hook`, which reads the inbox first). While a message waits it ends with `YIELD` instead of starting it. The driver then clears `WAITING_ON` (a loop that yields has no job open), and rule 11 sends the message before any worker of the next task.
- In the design phase, when the design loop returns with its next job or consult while a message waits, the driver goes back to where the run is first. Rule 11 sends the message, and the design loop then prints the same job again, told that the docs moved. A message that comes while a relay waits for its answer is sent at the design loop's next return.
- After a fallback took a relay over, the user's answer to it comes as a message. `status` no longer shows the relay as open, so the session sends it with `message`; a `reply --file` that comes after the take-over is written as a message too. It reaches the fallback Flight Director as job `user-message`.
- Once the queue is empty, once the final checks have passed (`VERIFIED`), and between landing and the report, the driver goes back to where the run is while a message waits (or a stop was asked for), so rule 11 sends it before the next step. `STEP` already names that step.
- With no loop running, rule 11 sends it when the driver next starts.
- A loop held back for the owed test launch runs again before rule 11 applies, so the message still waits for the task in progress.

A message that arrives while the report is being written stays in `PENDING_MESSAGES`: the run ends with that report.

## The stations

| `STEP` | Station |
| --- | --- |
| `1 probe` | Test launch at intake |
| `2 design` | Design, entered when the Flight Director's job had no saved result: its Flight Director was interrupted |
| `run_design ...` | The design loop |
| `3 setup` | Set up execution, entered again at item 2 |
| `run_task ...` | The task loop |
| `run_finish ...` | The final checks |
| `5 4`, `5 5`, `5 6` | Landing, from that item on |
| `5 7` | The report (also the station a stop goes to) |

### Test launch at intake (`1 probe`)

Test-launch the picks (`probe` set `step1`: the Flight Director, Range Safety, the Crew and the Crew's model at `CREW_TOP`). On `PROBED`, set `STEP="2 design"` and start the Flight Director on `FIRST_JOB` (default `start`) with `FIRST_JOB_INPUT` (default `none`), kept open. `PROBE_FAILED <pair> <file>`: emit `FATAL` with a file that holds `<file>`'s contents and the line "The test launch of <pair> failed, so the run stops here." A usage limit is handled as "Usage limits" says; the retry runs the test launch again, and once it has passed the station comes again.

### Design (`2 design`)

A driver that starts at `2 design` with no saved result first resumes the interrupted Flight Director, when all of these hold:

- `LAST_JOB` names the job;
- a conversation is known: `DIRECTOR_CONVERSATION_ID`, or else `WORKER_CONV` when `WORKER_TAG` starts with `director-` (a driver killed during a start);
- `ROLE_DIRECTOR` is `DIRECTOR_PAIR`, the pair that conversation was started on, which every `start` and `send` records (a `start` also drops the conversation it replaces);
- `DIRECTOR_RESUMED` is not `<LAST_JOB>:<LAST_JOB_INPUT>`: a job's resume is tried once. A resume held back before its worker started ("Before a worker starts") was not tried.

It sets `DIRECTOR_CONVERSATION_ID`, builds the job's spec as a `send` does, and writes `<that spec's name>-resumed.txt` next to it: the line "You were interrupted while working on this job. Carry on with it.", an empty line and the spec. That file becomes `LAST_DIRECTOR_SPEC` (so a retry after a usage limit repeats it) and is sent. `LOST` or `FAILED` is "A failed Flight Director call", and so is a driver that finds nothing to resume. A driver paused by a signal during a `start` keeps `WORKER_CONV`, so the next driver resumes that conversation as it does after a kill. A test launch the next driver makes first does not lose it ("When a driver starts").

### The design loop (`run_design ...`)

`Design.advance()` with no arguments, which prints the job or consult it is waiting on again. The design loop is told `moved` when `DOCS_MOVED` is `yes` (a `user-message` job committed in the docs worktree), and the key is cleared after the call.

The design loop writes `WAITING_ON=director` with each new job or consult, before anything has sent it. After a call of the design loop, the driver clears that mark, so rule 11 sees no open job. One case is different: the key already said `director` before the call. Then an earlier driver stopped before it finished that job. The driver keeps the key, and the job is sent first.

### Set up execution (`3 setup`)

Eight items, in order. Item 1 runs only after the plan is approved; a driver that starts at `3 setup` enters at item 2, and item 4 is skipped once `BASELINE_OK` is `yes`. An item that sends a Flight Director job ends there: the job's result carries the set-up on ("The Flight Director's result").

1. Close the design conversation (`DIRECTOR_CONVERSATION_ID`, `DIRECTOR_KEEP_OPEN` cleared), set `PHASE=execution` and `STEP="3 setup"`. Every later Flight Director job starts a fresh worker.
2. Copy the manifest's values into the state: `FEATURE_BRANCH`, `CONVENTION_PATHS`, `PR_TARGET` (each only when present), `DESIGN_FILE`, `DECISIONS_LOG`, `TASKS`, `GROUND_CREW_PAIR`, `BASELINE_SKIP` (empty when absent), `DRIFT_CHECK` (`no` when absent). An unreadable manifest is an `ERROR`.
3. `workspace.py init-impl`: the feature branch and the implementation worktree. A failure is `ERROR init-impl: <its output>`. What a baseline killed mid-run left is removed first ("A gate that was stopped").
4. The check commands on the start commit, with the `gate.py` commands of item 4 (single repo: `--prefix VERIFY`, then again without it when the manifest has `GATE_` lines; multi-repo: the same per repo that has `VERIFY_<k>_` lines). All pass: `BASELINE_OK=yes`. Exit 2 or 64: `ERROR` with the output. A failing check adds 1 to `BASELINE_FAILS` and sends job `baseline-failed` with the log; the third is `ERROR baseline failed three times: <log>`. The log is kept as `BASELINE_PENDING`, in the same write as the count, until the job's `FLIGHT_MANIFEST_FIXED` or `STOP`. A driver that comes to this item while it is set (the job was held back before its worker started, by a usage limit's stop, nobody listening or the owed test launch, or was cut off) sends the same job with that log again, without running the checks again: they would count the same failure twice.
5. `<RUN_DIR>/queue.txt`: the `TASKS` ids, space-separated.
6. `validate_meta.py tasks` and `harness-pair`, their output in `<RUN_DIR>/validate-<n>.txt`. Both pass: `META_FAILS=0`. Otherwise `META_FAILS` + 1 and job `fix-meta` with that file; the third is `ERROR the plan failed validation three times: <file>`. The file is kept as `META_PENDING` until the job's `META_FIXED` or `STOP`, and a driver that comes to this item while it is set sends the same job again without validating again, as item 4 does.
7. Test-launch the plan's pairs (`probe` set `step3`). `PROBED`: `STEP3_PROBED=yes`. `FIX_META <file>` (a pair the Flight Director chose failed): as a failed validation in item 6, with that file (a driver that comes back to the set-up sends it again at item 6).
8. Say "Plan approved: <n> tasks. Implementation is starting." ("1 task" for one) and "Live progress: <RUN_DIR>/progress.log (worker logs in <RUN_DIR>/logs/).", and set `STEP="run_task start"`: the task loop is next.

### The task loop (`run_task ...`)

`Loop.advance`, which carries on from its phase. It runs every queued task and returns only when it needs the driver ("The task loop's statuses"). For each `MERGED <id> <head>` it printed, the driver says "Merged task <id> at <head>." and writes the same line to the mission log. It does this even when the call ends without a status, because the driver stopped it before a worker started. Only a killed driver can lose that line.

The loop is told `moved` when `DOCS_MOVED` is `yes`, and the key is cleared after the call. An answer to a worker's question (`ANSWER`) whose worker is held back at its launch, or meets `ERROR NOT_PROBED` there (a pair with no launch style of its own, as a run adopted from 1.6.0 could have), stays with its question (`TASK_ASK_ANSWER_<id>`): the loop's next call, the one made again after the test launch included, gives it to the worker that asked.

### The final checks (`run_finish ...`)

`Finish.advance`: the final review, final-fix rounds, verification and the drift check, told `moved` as the task loop is. A final fix they queued runs in the task loop, whose empty queue comes back here. They set `STEP` back to `run_finish review` as they queue it. So while a queued task is not built yet (`FIN_PHASE` is `review` and `queue.txt` is not empty), the station runs the task loop first: a new final review without the fix would be wrong.

### Landing (`5 4` to `5 6`)

Items 4 to 6 of the finish (the numbers `STEP` uses), from the item `STEP` names; the driver sets `STEP="5 <item>"` as it enters each. Each is safe to enter again, so a driver that comes back to one does it again.

4. Unless `BASE_DRIFT_OK` is `yes`: `base-drift.sh <MAIN_CHECKOUT> <PR_TARGET> <FEATURE_BRANCH>` (multi-repo: each repo a task was merged into, with `<REPO_PATH_k> <PR_TARGET_k> <FEATURE_BRANCH_k>`).
   - Exit 0 everywhere: `BASE_DRIFT_OK=yes`.
   - Exit 1 anywhere: ask the driver's prompt `base-drift` with the words `continue` and `keep`. Its text is the output (in a multi-repo run, under each repo's name) and "`<PR_TARGET>` moved while this run worked. Reply "continue" to land the branch as it is (a PR will show any conflicts), or "keep" to keep the branch without landing it." `continue` sets `BASE_DRIFT_OK=yes` and carries on; `keep` goes to item 6.
   - Exit 64: say the output and carry on. Any other exit is an `ERROR`.

   Then send job `pr` with the passing verification log (`VERIFY_LOG`), except when no repo to land can open a PR: `START_HOW` is `no-remote` and `REQUIREMENTS_SOURCE` is `written` (in a multi-repo run, for every touched repo). Hand the landing to the session: write `<RUN_DIR>/landing.txt`, emit `LANDING <that file>`, set `WAITING_ON=user` and stop with `needs-user`. The file has `KEY=VALUE` lines:

   | Key | Value |
   | --- | --- |
   | `VERIFY_LOG` | the passing verification log |
   | `MODE` | `pr` when the `pr` job ran, else `no-remote` |
   | `PUSH_NOW` | `yes` for a `jira` run, else `no` |
   | `PR_READY` | only when the `pr` job ran: the words after `PR_READY`, each with a space in double quotes (the title and body files; multi-repo: the manifest) |

   The session lands the branch and answers `reply --landed` with `pr=<url>`, `merged-local` or `kept`, each after `<repo>:` in a multi-repo run. The driver writes `PR <url>` to the mission log for each PR, and for the other results how the branch landed (the report reads it). A driver that reaches item 4 when the newest `LANDING` is already answered carries on at item 5 with that answer, so the session is never asked to land twice.
5. A `jira` run with at least one PR: send job `jira-close` with the PR URLs. Its `RESULT: JIRA_DONE <line>` is written to the mission log and landing goes on. (A run 1.6.0 stopped here has no answer on record: its `jira-close` job, when it sent one, is sent again.)
6. `workspace.py remove-impl`. A failure is said, and no branch is deleted. Otherwise each feature branch the session merged locally is deleted (`git branch -d`; a refusal is said, and a branch already gone is left be). Then the report.

### The report (`5 7`)

`costs.py` writes `<RUN_DIR>/costs.md` (a failure is said), then job `report` with "<RUN_DIR>/mission-log.md <RUN_DIR>/costs.md". Its `RESULT: REPORT <path>`: emit `DONE <path>`, set `PHASE=done` and `WAITING_ON` empty, and stop with `done`. When the outbox already has a `DONE` (a driver killed right after it showed the report), the run is recorded as done without a second report. A stop (`autopilot.py stop`, a loop's or the Flight Director's `STOP`, a prompt's "stop") comes straight here, in any phase.

## The Flight Director's result

A result is routed by its first line, `RESULT: <WORD> ...`, and by where the run is. The first row that matches acts. A result that hands a file on must name it, and the file must exist: `ANSWER`, `PLAN_APPROVED` and `REPORT` one file, `PR_READY` one or more, each of them there. Without it, no row takes the result. Nor does any row take a result of job `user-message` other than `NOTED` (or a fallback's `RESUMED`, which leaves `LAST_JOB` as it was).

| First line | Where | The driver |
| --- | --- | --- |
| `RESULT: NOTED` | the job was `user-message` | drop that message from `PENDING_MESSAGES`, set `DOCS_MOVED=yes`, and go back to where the run is |
| `RESULT: RESUMED` | design phase | send `LAST_JOB` with `LAST_JOB_INPUT` again |
| `RESULT: NEED ...`, `RESULT: COMMITTED` | design phase | the design loop with that result (`Design.advance(result)`) |
| `RESULT: ANSWER <file>` | `STEP` starts `run_design` | the design loop with that answer (`Design.advance(answer)`) |
| `RESULT: PLAN_APPROVED <file>` | design phase | record `<file>` as `FLIGHT_MANIFEST`, then set up execution from item 1 |
| `RESULT: FLIGHT_MANIFEST_FIXED` | `STEP` is `3 setup` | read `BASELINE_SKIP` from the manifest again; set-up from item 4 |
| `RESULT: META_FIXED` | `STEP` is `3 setup` | read `GROUND_CREW_PAIR` from the manifest again; set-up from item 6 |
| `RESULT: STOP` | `STEP` is `3 setup` | a stop is asked for: the report station |
| `RESULT: ANSWER <file>` | `STEP` starts `run_task` or `run_finish` | that loop with the answer |
| any other `RESULT:` line | `STEP` starts `run_task` or `run_finish` | that loop with the result; the loop judges it |
| `RESULT: PR_READY ...` | `STEP` is `5 4` | write `landing.txt` and emit `LANDING` |
| `RESULT: JIRA_DONE <line>` | `STEP` is `5 5` | write the line to the mission log; landing goes on at item 6 |
| `RESULT: REPORT <path>` | `STEP` is `5 7` | emit `DONE <path>`; the run is done |
| anything else, one of these elsewhere, one without the file it names, or a `user-message` job's other than `NOTED` | | a failed Flight Director call (below) |

## A Flight Director call

Every Flight Director call is one `run_director` call and the routing of its result line. In the design phase a job goes to the open conversation (`send`); after plan approval every job starts a fresh Flight Director. In the design phase with no open conversation, only `FIRST_JOB`, `start`, `prepare-plan`, `resume` and `report` start one, kept open. A Flight Director started on any other job would take itself for one started after plan approval and look for the flight manifest and the plan (`references/flight-director.md`). So a design job sent while no conversation is open (a switch of the Flight Director pick dropped it, and the design loop prints its job again, or rule 11 sends a message) is recorded as `LAST_JOB` and `LAST_JOB_INPUT` and goes through "A failed Flight Director call": a fallback takes the design over from the relay files, and its `RESULT: RESUMED` sends the job into the fallback's conversation. Each job started or sent is a mission-log line, `Flight Director job <job> (<pair>)`.

The pair: in the design phase, `ROLE_DIRECTOR`. After plan approval, `ROLE_DIRECTOR` for `consult`, `escalate`, `final-review`, `verification-failed`, `drift-done`, `baseline-failed` and `user-message`; for `fix-meta`, `pr`, `jira-close` and `report`, `GROUND_CREW_PAIR` once `STEP3_PROBED` is `yes`, else `ROLE_DIRECTOR`. A `reply` or `notify-ack` uses the pair of `LAST_JOB`.

| Result line | The driver |
| --- | --- |
| `RESULT <saved>` | Clear `OPEN_RELAY`, `OPEN_USAGE_PROMPT`, `LAST_DIRECTOR_OP`, `LAST_DIRECTOR_ARG`, `LAST_DIRECTOR_RESULT` and `WAITING_ON`; route `<saved>` (the table above). A result a row takes sets `JOB_RETRIES=0`. |
| `RELAY <path> <saved>` | `OPEN_RELAY=<path>`, `FALLBACKS=0`, `WAITING_ON=user`; emit `RELAY <path>` and stop with `needs-user`. The user's answer goes back to the conversation (rule 4). |
| `NOTIFY <path> <saved>` | Clear `OPEN_RELAY`, emit `NOTIFY <path>`, then `notify-ack` at once. |
| `LOST ...`, `FAILED ...` | A failed Flight Director call (below). |
| `USAGE_LIMIT <detail>` | Record the call (`LAST_DIRECTOR_OP`; `LAST_DIRECTOR_ARG`: the spec for `start` and `send`, the user's file for `reply`), then "Usage limits"; the retry repeats that call. |
| `ERROR ...` | Emit it; stop with `error`. |

Relay and notice files reach the session as their paths, never rewritten. A path with a space is in double quotes on `run_director`'s line; the outbox item holds it as it is, and `wait` quotes it again.

**A failed Flight Director call.** In the design phase ("Flight Director lost"): start a fallback Flight Director with job `resume`, kept open, whose input is `open-relay=<OPEN_RELAY>` when a relay is open, else `none`; it reads the relay files, which hold the whole conversation with the user. `LAST_JOB` and `LAST_JOB_INPUT` stay as they were, and its `RESULT: RESUMED` sends that job again. `FALLBACKS` counts the fallbacks in a row: it goes up by 1 for each that ran (not one held back before it started, and not again for a retry of its call after a usage limit), and it goes back to 0 only when a job gets somewhere: a `RELAY`, or a `RESULT` the table above takes, other than `RESUMED`. A fallback's `RESUMED` says only that it read the documents, so a job that loses its Flight Director every time still reaches the limit; a `NOTIFY` and a `RESULT` no row takes leave the count too. Instead of starting the third, the driver asks its own prompt `fallbacks`: "The Flight Director was lost three times in a row. Reply "retry" to start another, or "stop" to end the run." `retry` sets `FALLBACKS=0` and starts one; `stop` goes to the report. After plan approval ("A fresh Flight Director fails"): `JOB_RETRIES` + 1; at 1 the same job is sent again; at 2 the driver asks "The Flight Director failed twice on job <LAST_JOB>. Reply "retry" to try again, or "stop" to stop the run." `retry` sets `JOB_RETRIES=0` and sends the job again; `stop` goes to the report. `JOB_RETRIES` goes back to 0 only when a `RESULT` the table above takes, so a job whose results no row takes reaches the question as one that is lost does.

## Test launches

| Status (`probe.py`) | The driver |
| --- | --- |
| `PROBED` | Go on. |
| `PROBE_FAILED <pair> <file>` | Emit `FATAL` with a file holding `<file>`'s contents and the station's line; stop with `fatal`. |
| `USAGE_LIMIT <pair> <detail>` | "Usage limits", as "The test launch of <pair>"; the retry runs the same test launch. |
| `FIX_META <file>` | Only from set `step3`: set-up item 6's failure path with that file. |
| `ERROR ...` | Emit it; stop with `error`. |

## The design loop's statuses

| Status (`run_design.py`) | The driver |
| --- | --- |
| `DIRECTOR_JOB <job> <input>` | Send that job (or, while a message waits, rule 11 first); the input is everything after the job name, unchanged. |
| `CONSULT <ask file>` | Send job `consult` with the ask file (or, while a message waits, rule 11 first); its `RESULT: ANSWER <file>` goes back to the design loop. |
| `USAGE_LIMIT <pair> <detail>` | "Usage limits", for the test launch of `<pair>`; the retry calls the design loop again. |
| `ERROR ...` | Emit it; stop with `error`. |

## The task loop's statuses

| Status (`run_task.py`) | The driver |
| --- | --- |
| `QUEUE_EMPTY` | The final checks (or, while a message waits, rule 11 first). In `PHASE=finish` the queue held a final fix: back to the final checks. |
| `ESCALATE <input>` | Send job `escalate` with everything after the word. |
| `FIX_META <file>` | Send job `fix-meta` with the file. |
| `CONSULT <ask file>` | Send job `consult` with the ask file; its `RESULT: ANSWER <file>` goes back to the loop. |
| `YIELD` | Clear `WAITING_ON` and go back to where the run is, whose rule 11 sends the waiting message. |
| `PROMPT <file> <word>...` | With the usage-limit words (`retry switch pause stop`): "Usage limits" (below). Otherwise emit it as the loop wrote it and stop with `needs-user`; the reply goes back to the loop (rule 4). |
| `PAUSED <file>` | Say "Paused. Say "capcom: switch" to change the picks, or "continue my mission run for <TOPIC>" to carry on.", the words the session says for `capcom: pause`, then stop with `paused`. `wait` reports that stop as `IDLE`, on which the session says nothing, so the note is what tells the user. |
| `SWITCH <file>` | Emit `SWITCH`; stop with `needs-user`. |
| `STOP <reason>` | A stop is asked for: the report station. |
| `ERROR ...` | Emit it; stop with `error`. |

The file of a `PROMPT` is printed unquoted, so a run folder with a space in its path is told apart from the words by the file that exists.

### A Crew round that was interrupted

A task found in its implement or fix round (the call or driver before this one ended while the Crew's worker ran, or was about to), and a `retry` at the usage-limit prompt of such a round, the driver's own retry included, keep the worktree as it is: nothing is discarded. The loop resumes the round's conversation (`IMPL_CONVERSATION_ID_<id>`, or `WORKER_CONV` when `WORKER_TAG` is the round's) with a message that says why it was interrupted, once for each round (`RESUMED_ROUND_<id>`) and only while the task's pair is unchanged. A starting driver records that `WORKER_CONV` in `IMPL_CONVERSATION_ID_<id>` ("When a driver starts"), so a worker that comes first does not lose it. Otherwise, or when the resume fails, a new worker gets the round's spec. When a worker of the round had started or the worktree has uncommitted changes, that spec ends with a hand-over note of at most 4000 characters built from git and `progress.log` (`<RUN_DIR>/specs/<id>-handoff-<n>.md`, framed by `references/templates/handoff.txt`). Reviewers and commit rounds are not resumed this way: a reviewer is started fresh with the tree put back to the reviewed commit.

### A gate that was stopped

`gate.py` puts its worktree back at the commit it checked even when a signal stops it: a pause sends TERM, and it kills the running check, puts the worktree back and exits with 128 plus the signal's number. Only SIGKILL or a dead machine can leave a check's output behind. So every gate run (the baseline, the task loop's gate before a review, verification) records `GATE_RUNNING=<head> <worktree>` while it runs (`run_task.run_gate`). When the next start finds the key set, it puts that worktree back at that head (`discard-changes.sh`, logged) before the task loop's tree check, `init-impl` or the next gate. So the output is never taken for the Crew's uncommitted work, which would start a commit round, or refused as a dirty tree (`TREE_DIRTY`). A worktree that cannot be put back is an `ERROR`.

## The final checks' statuses

| Status (`run_finish.py`) | The driver |
| --- | --- |
| `VERIFIED <log>` | Set `STEP="5 4"` and `VERIFY_LOG=<log>`, then landing (or, while a message waits, rule 11 first). |
| `DIRECTOR_JOB <job> <input>` | Send that job. |
| `RUN_QUEUE <id>` | The task loop, which builds the final fix. |
| `CONSULT`, `PROMPT`, `PAUSED`, `SWITCH`, `STOP`, `ERROR` | As for the task loop, with the final checks in its place. |

## Every source

Two lines are handled before any table. A line that starts `bad usage` (exit 64) means the driver built a wrong call: it is emitted as `ERROR BAD_USAGE <source>: <line>`. `ERROR NOT_PROBED <pair>` means a pair had no recorded launch style (a run adopted from 1.6.0 that borrowed one, for example): the driver test-launches that pair (`probe` set `pair`) and makes the call again; a failed launch is `FATAL` with the intake line. A loop is called again with nothing: it carries on from its phase, where an answer it could not hand to its worker waits with the question. Any other status no table lists is `ERROR UNROUTED <source> <line>`: nothing is guessed.

A status other than `ERROR` settles the step: `DRIVER_CRASHES` goes back to 0, and so does `USAGE_AUTO_RETRIES` unless the status is a usage limit. Unless it is a usage limit, a loop's `PAUSED` or its `SWITCH`, `USAGE_STEP` is cleared too: a round interrupted later is told it was paused, switched or stopped unexpectedly, not stopped by a limit that came before. A pause or a switch at a loop's usage prompt leaves the step unfinished, so its round is still told it stopped for the limit.

## Usage limits

A limit comes from five places: a Flight Director call, a test launch, a design worker's test launch, a task-loop prompt and a final-checks prompt. All five go to one function (`stations.usage`) with the call a retry repeats, kept as `USAGE_RETRY_CALL`: `director`, `probe <set>`, `probe pair <pair>`, `design`, `task` or `finish`. The worker runner has recorded the limit in `USAGE_PAIR`, `USAGE_DETAIL`, `USAGE_RESET` (epoch seconds, empty when unknown) and `USAGE_STEP` (the worker's label). A service that reports it is overloaded counts as a limit that resets `OVERLOAD_RETRY_SECONDS` later. A wait or a retry never changes a pair.

`USAGE_AUTO_RETRIES` counts the retries the driver made by itself for one step. The step is `USAGE_STEP` without the number at its end, since a reviewer's label gets a new number each time its review is started, and without the `-resume` or `-resumed` a resumed worker's label ends in, so a round's limits count against one step whether or not its worker was resumed; it is kept as `USAGE_LAST_STEP`, and a limit of another step starts the count at 0. It also goes back to 0 whenever a loop or a Flight Director call returns a status other than `ERROR` and other than a usage limit.

### The driver waits

When the reset time is known, is at most `USAGE_WAIT_MAX` seconds away and the step has been retried fewer than 3 times in a row, the driver does not ask. It sets `USAGE_WAIT_UNTIL` to the reset time plus `USAGE_RESET_MARGIN` seconds, and only then says "Usage limit on <pair>. The run waits until <HH:MM> and then finishes the interrupted step. Say "capcom: switch" to change the picks instead." and logs `usage limit on <pair>: waiting until <HH:MM>, then retrying`, so a driver killed in between resumes the wait and does not say it again. Every `<HH:MM>` about a wait, `wait`'s note and `status` included, is `USAGE_WAIT_UNTIL` in local time. When that time has already passed, nothing is said or logged about a wait: the driver retries at once. It sleeps in ticks of at most 1 second and reads the inbox on each:

- `pause` (a signal) ends the driver and leaves `USAGE_WAIT_UNTIL`; the next driver waits out the rest (rule 8), or retries at once when the time has passed.
- A `stop` request ends the wait for good (`USAGE_WAIT_UNTIL` and `LIMIT_RETRY` are cleared), and the report is next.
- A limit met while the report is written for a stop is waited out like any other. A driver started during that wait finishes it before it writes the report.
- `switch.py apply` clears `USAGE_WAIT_UNTIL`, `USAGE_AUTO_RETRIES`, `LIMIT_RETRY`, `USAGE_RESET` and `USAGE_STEP`. When the driver's usage prompt is open (`DRIVER_PROMPT=usage`, the user typed `capcom: switch` instead of replying), it answers the prompt with a `taken-over` item, which the driver hands on as nothing, and keeps a Flight Director call whose pick it kept to be asked about again (`OPEN_USAGE_PROMPT`): the run is where the reply `switch` leaves it.

At the deadline it clears `USAGE_WAIT_UNTIL`, adds 1 to `USAGE_AUTO_RETRIES`, sets `LIMIT_RETRY=launch`, logs `usage limit on <pair>: retrying` and makes the call again.

### After the limit

The step is the one worker call the limit interrupted. It is finished with or without a listener (row 2 of "Before a worker starts"). The steps that need no worker, such as the tree check, the gate and a merge, still run. `AFTER_LIMIT` says what follows:

| | A session is listening | Nobody is listening |
| --- | --- | --- |
| `AFTER_LIMIT=stop` (the default, also when unset) | The run stops with `limit` before the next worker. | The same. |
| `AFTER_LIMIT=continue` | The run carries on. | The run stops with `unattended` before the next worker. |

### The driver asks

When the reset time is unknown or further away than `USAGE_WAIT_MAX`, or the step has been retried 3 times in a row, the driver asks its own prompt `usage`: the fixed text ("<who> hit its model's usage limit: <detail>", then the `retry`, `switch`, `pause`, `stop` sentence) and, when the reset time is known, "The limit resets at <YYYY-MM-DD HH:MM>. Reply "wait" to wait until then and retry." The words are `retry`, `wait` (only when the reset time is known), `switch`, `pause` and `stop`.

For a loop's usage-limit prompt, `<who>` is taken from the loop's prompt file, and `<detail>` is `USAGE_DETAIL` (the file's own detail when a 1.6.0 run recorded none). The loop's prompt stays open in the loop's state.

- `retry` sets `USAGE_AUTO_RETRIES=0` and repeats the call. Like the driver's own retry, its worker starts before any owed test launch (row 5 of "Before a worker starts"). When a switch of the Flight Director pick has dropped the call a Flight Director prompt was about (`LAST_DIRECTOR_OP`), there is nothing to repeat: the step sends its job again.
- `wait` sets `USAGE_AUTO_RETRIES=0` and waits for the reset time as above, then retries.
- For a loop's prompt, `switch`, `pause` and `stop` go to the loop: `switch` prints `SWITCH` and `pause` prints `PAUSED` (the driver says the pause line and stops with `paused`), both leaving the prompt open; `stop` goes to the report.
- For the other calls, `switch` prints `SWITCH`, and `pause` says "Paused. Say "capcom: switch" to change the picks, or "continue my mission run for <TOPIC>" to carry on." and stops with `paused`. Both keep a Flight Director call to be asked about again (`OPEN_USAGE_PROMPT`, rule 6), unless the switch drops it; a test launch or the design loop is made again by its station. `stop` goes to the report.

A 1.6.0 run's open prompt (rule 6) comes with no reset time, so it is always asked.

## Runs started on 1.6.0

A state without `STATE_VERSION` is adopted by the first driver that runs it. It sets the version, test-launches the run's pairs when needed (rule 2), and then carries on from the same keys 1.6.0's "Resume a run" read: an open relay is shown (rule 7), a usage prompt asked again (rule 6), a saved result routed (rule 9), and otherwise `STEP` picks the station. A pair 1.6.0 never test-launched is test-launched when a call first needs it (`ERROR NOT_PROBED`, or before an answer to its question).
