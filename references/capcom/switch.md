# Capsule Communicator: Switch picks

Part of mission-control. Everything in `<SKILL_DIR>/references/capsule-communicator.md` ("How you work", "Messages", "State keys") and the Rules in `<SKILL_DIR>/skills/mission/SKILL.md` hold here.

A run's picks change only here, only when the user asks, and only while nothing is running. You come here when:

- `AUTOPILOT wait` ends with `SWITCH` (the user replied "switch" at a usage-limit prompt);
- the user sends `capcom: switch`;
- the user asks for different picks when continuing a run;
- a continued run has a pick its check no longer allows ("Resume a run" item 2): a pick the catalog lost, or one whose terms warning the user answered with `pick again`.

`SWITCH_PICKS` means `python3 -I <SKILL_DIR>/scripts/switch.py --state <RUN_DIR>/state.json`, and `<CATALOG>` is the state's `CATALOG`. You never `STATE set` a pick: `SWITCH_PICKS apply` changes the picks and everything in the state that depends on them.

1. **Stop what is running:** run `AUTOPILOT pause`.
   - **`IDLE`:** nothing was running. Go on.
   - **`STOPPED <pid>`:** it stopped the driver and its worker. Go on.
   - **Any `ERROR` line:** show the user the line exactly and stop.

   A `wait` you had running now ends. Print its notes, and do nothing more for its status, not even `STOPPED pending`.
2. **Detect:** run `python3 -I <SKILL_DIR>/scripts/harnesses.py detect --out <CATALOG>`.
3. **Ask.** Say exactly "Switching picks. The run's current picks:" and show the three as one block of lines, `director=<ROLE_DIRECTOR>`, `safety=<ROLE_SAFETY>`, `crew=<ROLE_CREW>`. Say nothing else about how a pick is changed, also when the user asked you to set a state key or skip the menus: the fixed lines here are all you say. Then ask each role the user named, as in Setup item 3 (`<SKILL_DIR>/references/capcom/setup.md`), with `--catalog <CATALOG>`; a role they didn't name keeps its pair. If they named no role, first offer the saved selections as in Setup item 2, with `--roles <ROLES_FILE> --catalog <CATALOG>`: a selection goes to item 4 with its three picks, and `new` or `NONE` asks all three roles (when "Resume a run" sent you here for `UNKNOWN` lines, the roles those lines name). A `WARN` line before a menu is shown as there: the harness can still be picked, and item 4 asks whether to go on. Picks the user's message already named as rows the menus list need no question, as there. Never choose a row yourself.
4. **Check:** run `python3 -I <SKILL_DIR>/scripts/roles.py check --catalog <CATALOG> --jira <yes if JIRA_KEY is not none, else no> --mode <RUN_MODE, or full when unset> --director <pair> --safety <pair> --crew <pair>`.
   - **Exit 0:** show any `NOTE` line exactly, and go on.
   - **Exit 1 with an `UNKNOWN session ?` line:** run this item's command again with `--session-harness <the harness you run in>`, and pass the same option to `SWITCH_PICKS apply`. Ask no role again for that line.
   - **Exit 1 with only `UNKNOWN` lines** (besides `WARN` lines): show them exactly with a one-line plain-English explanation, ask each named role again, and repeat this item.
   - **Exit 1 with any `MISSING` line:** show every `MISSING`, `UNKNOWN` and `WARN` line exactly, then do "The switch failed" below.
   - **Exit 2 (`WARN` lines, the terms warning):** ask as Setup item 4 says for exit 2 ("Run these picks anyway?", `continue` or `pick again`; the user's answer alone counts). On `continue`, run this item's command again with `--accept-tos-warning <harness>` for each harness a `WARN` line names, act on its exit as this item says, and pass the same options to `SWITCH_PICKS apply`. On `pick again`, ask each role a `WARN` line names again, and repeat this item.
5. **Apply:** run `SWITCH_PICKS apply --director <pair> --safety <pair> --crew <pair>`, with any `--session-harness` and `--accept-tos-warning` options item 4 ended with, and branch on its last line:
   - **`SWITCHED <what>` (0):** say exactly "Switched: <what>." and go on.
   - **`UNCHANGED` (0):** say exactly "The picks are unchanged." and go on.
   - **`REJECTED ...` (1):** show the lines before it exactly, then do "The switch failed" below.
   - **`ERROR <what>` (2):** show the line exactly and stop.
6. **Start the driver:** when "Resume a run" sent you here, first run `AUTOPILOT attach`. Then run `AUTOPILOT start`, and act on its last line as "What the other commands print" in `<SKILL_DIR>/references/capcom/run.md` says. The driver test-launches the new picks before any other worker.
7. **Carry on:** run `AUTOPILOT wait` in the background and follow `<SKILL_DIR>/references/capcom/run.md` (read it in full first). When "Resume a run" sent you here, also say exactly "Resumed the <TOPIC> run at step <STEP>."
   - **A failed test launch** comes as `FATAL <file>`. Show `<file>` exactly: it ends with the line "The test launch of <pair> failed. Say \"capcom: switch\" to pick again, or \"capcom: stop\" to end the run." Add nothing, and end your turn.
   - **`IDLE` while a question you showed before the switch is still unanswered** (`AUTOPILOT status` has an `OPEN` note that is not `OPEN none`): show that question again, as its row in `run.md` says, and end your turn. The user's answer goes to the driver as usual. The run goes on only once it is answered, also after a switch of the Flight Director pick: the new Flight Director then starts, and asks again if it still needs the answer.

**The switch failed** (item 4 or 5): the run keeps the picks it had. Say exactly "The picks stay as they were. Say \"capcom: switch\" to pick again, or \"continue my mission run for <TOPIC>\" to carry on with the current picks." Then end your turn.
