# Extending mission-control

Part of mission-control. Two checklists for someone who changes the plugin: adding a harness, and adding a worker kind or a step. Run `bash tests/run_all.sh` at the end of each. `references/driver.md` describes what the driver does.

## Adding a harness

A harness is a coding CLI that can run a worker headless. Everything one harness needs lives in its adapter; the other scripts ask the adapter. In the list, `<name>` is the harness's name in a pair (`<name>:<model>@<effort>`) and `<binary>` is its CLI's executable.

1. **Write the adapter module** `scripts/harness_<name>.py`: a subclass of `Adapter` (`scripts/harness_base.py`). It imports `harness_base`, never `harnesses.py`. Define every method in `Adapter.REQUIRED`, `build_exec_cmd`'s pieces (`json_output_args`, `stream_output_args`, `resume_flag`), `parse_stream_event`, what marks its sessions (`session_procs` or `session_env`), and its terms: `cross_harness_oauth` (`True` when the CLI's terms let another harness's session run it as a worker while it is signed in with an account, such as a subscription; `False` when they don't or you can't tell), `terms_url` and `terms_note` (the one line `roles.py` quotes when it warns about a pick on it). Read the docstrings in `harness_base.py` for the others (usage limits and reset times, environment variables, cumulative usage). Check each fact about the CLI live, and say in a comment where and when you saw it.
2. **Register it** with one line in `ADAPTERS` in `scripts/harnesses.py`, and import its class there.
3. **Record its fixtures** in `tests/fixtures/harness/`:
   - the output of each command `detect` runs (version, `--help`, the model list, the plugin list, the MCP list, and the sign-in status when it has such a command), each with an entry in `FIXTURE_FILES` in `scripts/harnesses.py`;
   - `<binary>_stream.ndjson`: the recorded stream of a real worker, ending in its result;
   - `<binary>_usage_messages.txt`: its usage-limit messages, one on each line.
4. **Run the contract test**, which names anything missing: `python3 -I -m unittest discover -s tests -p "test_harness_contract.py"`. It checks that the adapter lives in its own module, defines every required piece, has its fixtures and session marks, declares its terms, detects its own usage messages, and reads its recorded stream to a final result.
5. **Add the harness-name test's exceptions** in `tests/test_harness_names.py`: the module goes in `ADAPTER_MODULES`, and the new import in `harnesses.py` goes in `EXCEPTIONS`. Add the new names to its `NAME` expression, so no other script names the harness in code.
6. **Update the model-name test** `tests/test_no_hardcoded_models.py`: the module goes in `ALLOWED`. Add the harness's model and product names to `NAMES`.
7. **Record what you checked** in `references/cli-facts.md`, with the CLI's version and the date, and say what was not checked.

## Adding a worker kind or a step

A worker kind is one sort of worker the scripts start. A step is a part of a run that the driver does.

1. **Write the template** in `references/templates/`: the spec the worker gets, with `{{NAME}}` for each value. A template names no model and no harness.
2. **Add a `kinds.py` entry** in `scripts/kinds.py`: its templates, its access (`full` or `read`), its worktree, a regular expression for its tag, and its row in the cost report. Mind the order: the cost report takes the first match. `tests/test_kinds.py` checks the table against the templates and a recorded run.
3. **Write the call that starts it.** Build the spec with `common.build`, then start the worker with `WorkerRunner.run` (or `try_resume` to go on in a conversation), with a label that matches the kind's tag. No worker is started in any other way, so the driver's checks before a worker starts apply to it. A read-only worker gets `access="read"`, and its tree is checked afterwards.
4. **Add the route row** in `scripts/stations.py` for each new status line: `(source, first word)` in `ROUTES`, and its handler. Describe the status in the script's docstring as an `Exit <n>  <WORD>` line, since that is where the route test reads it. A new result of the Flight Director gets a row in `RESULT_ROWS`.
5. **Add the station**, when it is a step of its own: a function in `stations.py`, registered in `driver.STATIONS` under the first word of its `STEP`. Make it safe to enter again, because a driver can be killed at any moment. A usage limit goes to `stations.usage`.
6. **Run the test that fails on a status with no route:** `test_every_design_phase_status_has_a_route` (`tests/test_driver_design.py`) and `test_every_status_of_every_loop_has_a_route` (`tests/test_driver_run.py`). A new source of status lines is added to the list in one of them. At run time, a status with no row stops the driver with `ERROR UNROUTED <source> <line>`.
7. **Add what the session sees**, only when the driver writes a new kind of outbox item: the kind in `runbox.OUTBOX_KINDS` (and `AWAITING_KINDS` when the user must answer it), its row in `references/capcom/run.md`, and its status in `tests/test_instructions.py`.
8. **Describe it** in `references/driver.md`.
