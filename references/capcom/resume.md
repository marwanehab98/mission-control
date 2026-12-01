# Capsule Communicator: Resume a run

Part of mission-control. Everything in `<SKILL_DIR>/references/capsule-communicator.md` ("How you work", "Messages", "State keys") and the Rules in `<SKILL_DIR>/skills/mission/SKILL.md` hold here.

Use this in two cases:

- The user asks to continue a run.
- Your own context was compacted while you followed a run. First re-read `<SKILL_DIR>/skills/mission/SKILL.md` (or `<SKILL_DIR>/SKILL.md` in a flat install), `<SKILL_DIR>/references/capsule-communicator.md` and this file in full. If you had been told that this session no longer follows the run, do not resume it: wait until the user asks to continue it. If the compaction came before intake had set `STEP`, go on with `step-1-intake.md` instead.

One session follows a run at a time. The last session to attach is the one that follows it.

1. **Find the state file.** Run `python3 -I <SKILL_DIR>/scripts/workspace.py list-runs --main-checkout <the repo>` (single repo) or `--workspace <WORKSPACE_DIR>` (multi-repo). Each line is `<topic> <state file>`. A line may end with ` driver=<pid>`, which is not part of the file's path. Then run `STATE show`.
   - **No state file, or no `ROLE_DIRECTOR` in it:** say exactly "ERROR OLD_FORMAT_RUN remove <RUN_DIR> and start a new run" and stop.
   - **`SKILL_DIR` in it is not the folder you are running from** (the plugin root whose `references/` you are reading; a plugin update moves it): use the folder you are running from as `<SKILL_DIR>` from now on. Run `AUTOPILOT status`. If its notes show `DRIVER running <pid>`, run `AUTOPILOT pause`: you never write the state file while a driver runs. Then run `STATE set SKILL_DIR=<the folder you are running from>`.
   - **Print the observation deck's link again** ("Observation deck" in `<SKILL_DIR>/references/capsule-communicator.md`): run `DECK --link <RUN_DIR>` (with `--pill` on Antigravity) and print its line. Start nothing for it: the driver starts the deck.
2. **Check the picks.** The run keeps its `ROLE_*` picks. This item changes nothing in the run.
   - If the user asked for other picks, run "Switch picks" (`<SKILL_DIR>/references/capcom/switch.md`) from its item 1 in place of this item. Its items 6 and 7 finish the resume: do not come back to this file.
   - Run `python3 -I <SKILL_DIR>/scripts/harnesses.py detect --out <CATALOG>`, where `<CATALOG>` is the state's `CATALOG` (`<RUN_DIR>/catalog.json`, the file the run's workers read).
   - Then run `python3 -I <SKILL_DIR>/scripts/roles.py check --catalog <CATALOG> --jira <yes if JIRA_KEY is not none, else no> --mode <RUN_MODE, or full when unset> --director <ROLE_DIRECTOR> --safety <ROLE_SAFETY> --crew <ROLE_CREW>`. If it prints `UNKNOWN session ?`, run it again with `--session-harness <the harness you are running in>`.
   - **Exit 0:** show any `NOTE` line exactly, and go on to item 3.
   - **Exit 1 with any `MISSING` line:** show every `MISSING`, `UNKNOWN` and `WARN` line exactly and stop.
   - **Exit 1 with only `UNKNOWN` lines** (a pick the catalog no longer has; `WARN` lines may come with them): show them exactly. Then run "Switch picks" from its item 1, asking the roles those lines name. Its items 6 and 7 finish the resume: do not come back to this file.
   - **Exit 2 (`WARN` lines, the terms warning):** a run continued from another harness's session can need a harness whose terms do not let this session drive it, and a warning the user accepted before is asked again. Ask as Setup item 4 (`<SKILL_DIR>/references/capcom/setup.md`) says for exit 2 ("Run these picks anyway?", `continue` or `pick again`; the user's answer alone counts). On `continue`, run the check again with `--accept-tos-warning <harness>` for each harness a `WARN` line names, and act on its exit as this item says. On `pick again`, run "Switch picks" from its item 1, asking the roles the `WARN` lines name. Its items 6 and 7 finish the resume: do not come back to this file.
3. **Take the run over and carry on.**
   1. Run `AUTOPILOT attach`. It makes this session the one that follows the run: the `wait` of the session that followed it ends. Its notes include `STEP <STEP>`. It starts no driver, and the question that is open, if there is one, will be shown to you.
   2. Run `AUTOPILOT start`. Act on its last line as "What the other commands print" in `<SKILL_DIR>/references/capcom/run.md` says. A starting driver test-launches the picks first when it has to, and then carries on from where the run is.
   3. Run `AUTOPILOT wait` in the background.
   4. Say exactly "Resumed the <TOPIC> run at step <STEP>." Then follow `<SKILL_DIR>/references/capcom/run.md` (read it in full first).

If this session was already following the run when you attached, your earlier `wait` ends with `TAKEN_OVER`: print nothing and do nothing for it ("Your own attach" in `run.md`).
