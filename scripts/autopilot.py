"""The commands a session, or a person at a terminal, uses on a run's driver (driver.py).

Usage (every subcommand takes --state <RUN_DIR>/state.json):
  python3 -I autopilot.py start --state <S>                starts a driver, detached, unless one already runs
  python3 -I autopilot.py pause --state <S>                stops the driver and its worker (as switch.py pause does)
  python3 -I autopilot.py status --state <S>               what the run is doing; changes nothing
  python3 -I autopilot.py drive --state <S> [--foreground] the driver itself, which start runs; --foreground changes
                                                           nothing in it, and is what the tests and a person
                                                           debugging run

The last line of stdout is the status; earlier lines are notes. A path with a space is in double quotes.
  start   STARTED <pid>                     a driver was started
          RUNNING <pid>                     a driver already runs
          VERSION_MISMATCH <running> <this> the driver that runs is of another plugin version or folder (the two
                                            versions are given); nothing is done
          ERROR DRIVER_DID_NOT_START <log>  the new driver did not record itself within 10 seconds; its output is in
                                            <log>, <RUN_DIR>/logs/driver.log
  pause   STOPPED <pid> | IDLE | ERROR STILL_RUNNING <pid> (and switch.py pause's other ERROR lines)
  status  STATUS; its notes are DRIVER running <pid>|stopped <reason>|crashed|none, STEP <STEP>|none, OPEN <kind of
          the open question>|none, DECK <port> while a deck serves the run, USAGE_WAIT_UNTIL <value> during a usage
          wait, and the last 10 lines of the mission log
  drive   ERROR RUN_BUSY ... | ERROR MISSING_FILE <state> when it cannot hold the run
Any of them: ERROR BAD_RECORD <file> when a record in the run folder cannot be read.
Exit 0 whenever a status line was printed, whatever it says (drive: always, its end is in driver.json and the
outbox); 64 on bad usage, a missing state file included (not for drive); anything else is a fault in the command
itself, with a traceback.
"""
import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I drops the script dir from sys.path
sys.path.append(str(HERE.parent / "animation"))
import deck  # noqa: E402
import driver  # noqa: E402
import runbox  # noqa: E402
import switch  # noqa: E402
from run_director import quote_path  # noqa: E402

START_WAIT = 10  # seconds start waits for an exiting driver to let go of the run, and then for its own to record itself
POLL = 0.1
DRIVER_LOG_LIMIT = 5 * 1024 * 1024  # a larger driver.log is set aside as driver.log.1 before a driver starts


def read_state(state_path):
    """The run's state as a dict; {} when it cannot be read."""
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def driver_free(run_dir):
    """Whether nobody holds the run. Only the lock says so: the kernel releases it when its holder ends."""
    return switch.lock_free(run_dir / ".driver.lock")


# ---------------------------------------------------------------- start

def start(state_path):
    """Start a driver unless one runs: the status line."""
    run_dir = state_path.parent
    this = (driver.plugin_version(), str(driver.plugin_root()))
    deadline = time.monotonic() + START_WAIT
    while not driver_free(run_dir):
        record = runbox.read_driver(run_dir)
        if record is not None:
            if (record.get("plugin"), record.get("skill_dir")) != this:
                return f"VERSION_MISMATCH {quote_path(str(record.get('plugin') or 'unknown'))} {quote_path(this[0])}"
            if record.get("state") == "running":
                runbox.beat(run_dir)
                return f"RUNNING {record.get('pid')}"
        # Stopped, so on its way out; or it has taken the run and not yet recorded itself.
        if time.monotonic() >= deadline:
            break  # go on as if no driver held it: the new one finds the run busy if it still is
        time.sleep(POLL)
    runbox.beat(run_dir)  # before the new driver comes to its first worker
    return launch_driver(state_path)


def detached(cmd, log):
    """Start cmd in a process session of its own, so that it outlives this command and the session that ran it; its
    output is appended to log."""
    log.parent.mkdir(exist_ok=True)
    with log.open("ab") as out:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)


def launch_driver(state_path):
    run_dir = state_path.parent
    log = run_dir / "logs" / "driver.log"
    with contextlib.suppress(FileNotFoundError):
        if log.stat().st_size > DRIVER_LOG_LIMIT:
            os.replace(log, log.with_name("driver.log.1"))
    before = runbox.read_driver(run_dir)
    child = detached([sys.executable, "-I", str(HERE / "autopilot.py"), "drive", "--state", str(state_path)], log)
    deadline = time.monotonic() + START_WAIT
    while True:
        ended = child.poll() is not None  # looked at first: what an ended driver wrote is all there then
        record = runbox.read_driver(run_dir)
        # The record names the driver once it has started, and still does when it has already stopped again.
        if record is not None and record != before and record.get("pid") == child.pid:
            return f"STARTED {child.pid}"
        free = driver_free(run_dir)
        if record is not None and record.get("pid") != child.pid:
            # Another command's driver took the run first: it records itself as running after this launch (or before
            # it, when this one has already given up), or it ran after this launch and this one gave up.
            running = record.get("state") == "running" and not free
            if (running and (record != before or ended)) or (ended and record != before):
                return f"RUNNING {record.get('pid')}"
        if ended and free:
            break  # it gave up and nothing holds the run: waiting longer cannot help
        if time.monotonic() >= deadline:
            break
        time.sleep(POLL)
    return f"ERROR DRIVER_DID_NOT_START {quote_path(str(log))}"


# ---------------------------------------------------------------- notes

def deck_port(run_dir):
    """The port of the deck that serves this run, or None."""
    try:
        port = deck.saved_port(run_dir)
        return port if port is not None and deck.serves_this_run(port, run_dir) else None
    except Exception:  # noqa: BLE001 - whatever else listens on that port may answer anything; no run needs the deck
        return None


def driver_word(run_dir):
    free = driver_free(run_dir)  # looked at first: the record of a driver that has ended is final then
    record = runbox.read_driver(run_dir)
    if not free:
        return f"running {(record or {}).get('pid', 'unknown')}"
    if record is None:
        return "crashed" if (run_dir / "driver.json").exists() else "none"
    return f"stopped {record.get('reason')}" if record.get("state") == "stopped" else "crashed"


def describe(state_path):
    """The notes of status: the driver, the step and the open question."""
    run_dir = state_path.parent
    question = driver.open_question(run_dir)
    return [f"DRIVER {driver_word(run_dir)}", f"STEP {read_state(state_path).get('STEP') or 'none'}",
            f"OPEN {question['kind'] if question else 'none'}"]


# ---------------------------------------------------------------- the commands: each returns the lines to print

def cmd_start(state_path, ns):
    return [start(state_path)]


def cmd_pause(state_path, ns):
    return [switch.pause(state_path)[1]]


def cmd_status(state_path, ns):
    run_dir = state_path.parent
    state = read_state(state_path)
    lines = describe(state_path)
    port = deck_port(run_dir)
    if port is not None:
        lines.append(f"DECK {port}")
    if state.get("USAGE_WAIT_UNTIL"):
        lines.append(f"USAGE_WAIT_UNTIL {state['USAGE_WAIT_UNTIL']}")
    mission_log = run_dir / "mission-log.md"
    if mission_log.is_file():
        lines += mission_log.read_text(encoding="utf-8", errors="replace").splitlines()[-10:]
    return [*lines, "STATUS"]


COMMANDS = {"start": cmd_start, "pause": cmd_pause, "status": cmd_status}


def parser():
    ap = argparse.ArgumentParser(prog="autopilot.py")
    sub = ap.add_subparsers(dest="command", required=True)
    commands = {name: sub.add_parser(name) for name in [*COMMANDS, "drive"]}
    for command in commands.values():
        command.add_argument("--state", required=True)
    commands["drive"].add_argument("--foreground", action="store_true")
    return ap


def main(argv=None):
    try:
        ns = parser().parse_args(argv)
    except SystemExit as e:
        return 64 if e.code else 0
    if ns.command == "drive":
        return driver.Driver(ns.state).run()
    state_path = Path(ns.state).resolve()
    if not state_path.is_file():
        print(f"ERROR MISSING_FILE {quote_path(ns.state)}")
        return 64
    try:
        lines = COMMANDS[ns.command](state_path, ns)
    except runbox.BadRecord as bad:
        lines = [f"ERROR BAD_RECORD {quote_path(str(bad.path))}"]
    print("\n".join(lines), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
