# The driver: what it does at each station

Part of mission-control. The driver (`scripts/driver.py`) is the one long-lived process that carries a run from one stop to the next; `scripts/stations.py` holds what it does at each station and where every status line goes. This file describes them for a human reader, in the order a run goes through them. Where it and the code differ, the code is wrong or this file is out of date: fix one of them.

The session never runs a loop script or `run_director.py` itself while a driver runs. It reads what the driver writes to the run folder's outbox (`autopilot.py wait`) and answers with `autopilot.py reply`.

## Where the run is

Every time a station returns, the driver reads the inbox and then does the first of these that holds:

1. A stop was asked for: the report station.
2. `SWITCH_PROBE` is `yes` (`switch.py apply` changed the picks): test-launch the picks (`probe` set `step1`) before any other worker. On `PROBED` the key is cleared. A failed launch is `FATAL`, with the failure file's contents and the line "The test launch of <pair> failed. Say "capcom: switch" to pick again, or "capcom: stop" to end the run.", and the key stays set. Otherwise, once at a start that read an `attach` item or adopted a 1.6.0 run (a state without `STATE_VERSION`): test-launch the `resume` set with `--if-changed`, which launches nothing when the harness versions are unchanged and every pair has a launch style, and carry on. A failed launch there is `FATAL` with the intake line (below). This launch is part of starting up: it does not count as a settled step, so a driver killed soon after every start is still caught by its second crash. An `attach` read while the driver runs does not test-launch: its pairs already launch under the harness versions it started with.
3. A question is open and an inbox item answers it: the answer goes to what asked. A relay answered with a file goes back to the Flight Director's conversation (`run_director reply --file`, after `OPEN_RELAY` and `LAST_DIRECTOR_RESULT` are cleared and `WAITING_ON` is `director`). A prompt the driver asked itself goes to that prompt's handler.
4. A question is open and nothing answers it: stop with `needs-user`. Nothing is emitted again.
5. `LAST_DIRECTOR_RESULT` is `RESULT <saved>` and the file exists (a driver stopped between the Flight Director's answer and its routing): route `<saved>` as below. `NOTIFY <path> <saved>`: emit `NOTIFY <path>` unless an outbox item already carries it, then `notify-ack`.
6. A `fallback` item was read: in the design phase, start a fallback Flight Director ("Flight Director lost" below). The request stays recorded until that fallback's own call has returned a status other than `ERROR`, so a driver killed before then, or a call that ends in an error, leaves it to the next one; what the fallback's result leads to afterwards is the run going on, and never starts a second fallback. After plan approval it is logged and skipped.
7. By `STEP`, the station below. A `STEP` with no station is `ERROR UNROUTED state STEP=<STEP>`.

## The stations

| `STEP` | Station |
| --- | --- |
| `1 probe` | Test launch at intake |
| `2 design` | Design, entered when the Flight Director's job had no saved result |
| `run_design ...` | The design loop |
| `3 setup` | Set up execution, entered again at item 2 |

### Test launch at intake (`1 probe`)

Test-launch the picks (`probe` set `step1`: the Flight Director, Range Safety, the Crew and the Crew's model at `CREW_TOP`). On `PROBED`, set `STEP="2 design"` and start the Flight Director on `FIRST_JOB` (default `start`) with `FIRST_JOB_INPUT` (default `none`), kept open. `PROBE_FAILED <pair> <file>`: emit `FATAL` with a file that holds `<file>`'s contents and the line "The test launch of <pair> failed, so the run stops here." A usage limit asks the usage-limit prompt; its retry runs the test launch again.

### Design (`2 design`, and every Flight Director result in the design phase)

A driver that starts at `2 design` with no saved result does what "Flight Director lost" says: the job it sent may never have reached the conversation.

The Flight Director's result is routed by its first line:

| First line | Where | The driver |
| --- | --- | --- |
| `RESULT: NEED ...`, `RESULT: COMMITTED` | design phase | the design loop with that result (`Design.advance(result)`) |
| `RESULT: ANSWER <file>` | `STEP` starts `run_design` | the design loop with that answer (`Design.advance(answer)`) |
| `RESULT: RESUMED` | design phase | send `LAST_JOB` with `LAST_JOB_INPUT` again |
| `RESULT: NOTED` | the job was `user-message` | drop the message from `PENDING_MESSAGES`, set `DOCS_MOVED=yes`, and go back to where the run is |
| `RESULT: PLAN_APPROVED <file>` | design phase | record `<file>` as `FLIGHT_MANIFEST`, then set up execution from item 1 |
| `RESULT: FLIGHT_MANIFEST_FIXED` | `STEP` is `3 setup` | read `BASELINE_SKIP` from the manifest again; set-up from item 4 |
| `RESULT: META_FIXED` | `STEP` is `3 setup` | read `GROUND_CREW_PAIR` from the manifest again; set-up from item 6 |
| `RESULT: STOP` | `STEP` is `3 setup` | a stop is asked for: the report station |
| anything else, or one of these elsewhere | | a failed Flight Director call (below) |

### The design loop (`run_design ...`)

`Design.advance()` with no arguments, which prints the job or consult it is waiting on again. The design loop is told `moved` when `DOCS_MOVED` is `yes` (a `user-message` job committed in the docs worktree), and the key is cleared after the call.

### Set up execution (`3 setup`)

The items of `step-3-setup.md`, in order. Item 1 runs only after the plan is approved; a driver that starts at `3 setup` enters at item 2, and item 4 is skipped once `BASELINE_OK` is `yes`. An item that sends a Flight Director job ends there: the job's result carries the set-up on (the table above).

1. Close the design conversation (`DIRECTOR_CONVERSATION_ID`, `DIRECTOR_KEEP_OPEN` cleared), set `PHASE=execution` and `STEP="3 setup"`. Every later Flight Director job starts a fresh worker.
2. Copy the manifest's values into the state: `FEATURE_BRANCH`, `CONVENTION_PATHS`, `PR_TARGET` (each only when present), `DESIGN_FILE`, `DECISIONS_LOG`, `TASKS`, `GROUND_CREW_PAIR`, `BASELINE_SKIP` (empty when absent), `DRIFT_CHECK` (`no` when absent). An unreadable manifest is an `ERROR`.
3. `workspace.py init-impl`: the feature branch and the implementation worktree. A failure is `ERROR init-impl: <its output>`.
4. The check commands on the start commit, with the `gate.py` commands of item 4 (single repo: `--prefix VERIFY`, then again without it when the manifest has `GATE_` lines; multi-repo: the same per repo that has `VERIFY_<k>_` lines). All pass: `BASELINE_OK=yes`. Exit 2 or 64: `ERROR` with the output. A failing check adds 1 to `BASELINE_FAILS` and sends job `baseline-failed` with the log; the third is `ERROR baseline failed three times: <log>`.
5. `<RUN_DIR>/queue.txt`: the `TASKS` ids, space-separated.
6. `validate_meta.py tasks` and `harness-pair`, their output in `<RUN_DIR>/validate-<n>.txt`. Both pass: `META_FAILS=0`. Otherwise `META_FAILS` + 1 and job `fix-meta` with that file; the third is `ERROR the plan failed validation three times: <file>`.
7. Test-launch the plan's pairs (`probe` set `step3`). `PROBED`: `STEP3_PROBED=yes`. `FIX_META <file>` (a pair the Flight Director chose failed): as a failed validation in item 6, with that file.
8. Say "Plan approved: <n> tasks. Implementation is starting." ("1 task" for one) and "Live progress: <RUN_DIR>/progress.log (worker logs in <RUN_DIR>/logs/).", and set `STEP="run_task start"`: the task loop is next.

## A Flight Director call

Every Flight Director call is one `run_director` call and the routing of its result line. In the design phase a job goes to the open conversation (`send`), or starts one kept open when there is none; after plan approval every job starts a fresh Flight Director. Each job started or sent is a mission-log line, `Flight Director job <job> (<pair>)`.

The pair: in the design phase, `ROLE_DIRECTOR`. After plan approval, `ROLE_DIRECTOR` for `consult`, `escalate`, `final-review`, `verification-failed`, `drift-done`, `baseline-failed` and `user-message`; for `fix-meta`, `pr`, `jira-close` and `report`, `GROUND_CREW_PAIR` once `STEP3_PROBED` is `yes`, else `ROLE_DIRECTOR`. A `reply` or `notify-ack` uses the pair of `LAST_JOB`.

| Result line | The driver |
| --- | --- |
| `RESULT <saved>` | `JOB_RETRIES=0`, `FALLBACKS=0`; clear `OPEN_RELAY`, `OPEN_USAGE_PROMPT`, `LAST_DIRECTOR_OP`, `LAST_DIRECTOR_ARG`, `LAST_DIRECTOR_RESULT`; route `<saved>` (the design table above). |
| `RELAY <path> <saved>` | `WAITING_ON=user`; emit `RELAY <path>` and stop with `needs-user`. The user's answer goes back to the conversation (rule 3). |
| `NOTIFY <path> <saved>` | Emit `NOTIFY <path>`, then `notify-ack` at once. |
| `LOST ...`, `FAILED ...` | A failed Flight Director call (below). |
| `USAGE_LIMIT <detail>` | Record the call (`LAST_DIRECTOR_OP`; `LAST_DIRECTOR_ARG`: the spec for `start` and `send`, the user's file for `reply`), then the usage-limit prompt; its retry repeats that call. |
| `ERROR ...` | Emit it; stop with `error`. |

Relay and notice files reach the session as their paths, never rewritten. A path with a space is in double quotes on `run_director`'s line; the outbox item holds it as it is, and `wait` quotes it again.

**A failed Flight Director call.** In the design phase ("Flight Director lost"): start a fallback Flight Director with job `resume`, input `none`, kept open; `LAST_JOB` and `LAST_JOB_INPUT` stay as they were, and its `RESULT: RESUMED` sends that job again. After plan approval ("A fresh Flight Director fails"): `JOB_RETRIES` + 1; at 1 the same job is sent again; at 2 the driver asks "The Flight Director failed twice on job <LAST_JOB>. Reply "retry" to try again, or "stop" to stop the run." `retry` sets `JOB_RETRIES=0` and sends the job again; `stop` goes to the report.

## Test launches

| Status (`probe.py`) | The driver |
| --- | --- |
| `PROBED` | Go on. |
| `PROBE_FAILED <pair> <file>` | Emit `FATAL` with a file holding `<file>`'s contents and the station's line; stop with `fatal`. |
| `USAGE_LIMIT <pair> <detail>` | The usage-limit prompt, "The test launch of <pair> hit its model's usage limit: ..."; its retry runs the same test launch. |
| `FIX_META <file>` | Only from set `step3`: set-up item 6's failure path with that file. |
| `ERROR ...` | Emit it; stop with `error`. |

## The design loop's statuses

| Status (`run_design.py`) | The driver |
| --- | --- |
| `DIRECTOR_JOB <job> <input>` | Send that job; the input is everything after the job name, unchanged. |
| `CONSULT <ask file>` | Send job `consult` with the ask file; its `RESULT: ANSWER <file>` goes back to the design loop. |
| `USAGE_LIMIT <pair> <detail>` | The usage-limit prompt for the test launch of `<pair>`; its retry calls the design loop again. |
| `ERROR ...` | Emit it; stop with `error`. |

## Every source

Two lines are handled before any table. A line that starts `bad usage` (exit 64) means the driver built a wrong call: it is emitted as `ERROR BAD_USAGE <source>: <line>`. `ERROR NOT_PROBED <pair>` means a pair had no recorded launch style (a run adopted from 1.6.0 that borrowed one, for example): the driver test-launches that pair (`probe` set `pair`) and makes the call again; a failed launch is `FATAL` with the intake line. Any other status no table lists is `ERROR UNROUTED <source> <line>`: nothing is guessed.

A status other than `ERROR` settles the step: `DRIVER_CRASHES` goes back to 0.

## Usage limits

The usage-limit prompt is today's fixed text ("<who> hit its model's usage limit: <detail>", then the `retry`, `switch`, `pause`, `stop` sentence), asked as the driver's own prompt `usage` with those four words. `USAGE_RETRY_CALL` names the call a retry repeats: `director`, `probe <set>`, `probe pair <pair>` or `design`.
