"""The commands a session, or a person at a terminal, uses on a run's driver (driver.py).

Usage: python3 -I autopilot.py <subcommand> --state <RUN_DIR>/state.json [...]
  start                        starts a driver, detached, unless one already runs; then the run's observation deck
                               (animation/play.py --deck), detached too, unless one serves the run
  wait [--wait 300] [--batch 20]
                               waits for news from the run; the Capsule Communicator runs it in the background and
                               shows what it prints
  reply --file <path> | --word <word> | --landed <result>...
                               answers the open question, then does what start does: a RELAY with a file the session
                               wrote in RELAY_DIR, a PROMPT with one of its words, a LANDING with pr=<url>,
                               merged-local or kept, each after <repo>: in a multi-repo run; a `reply --file` to a
                               relay a fallback took over writes a `message` item instead, then as start
  message --file <path>        queues a user message that answers nothing, a file in RELAY_DIR; starts no driver
  after-limit continue|stop    queues what the run is to do after a usage limit
  attach                       makes this session the one that follows the run: the wait of the session that followed
                               it ends, and the open question is shown to this one; starts no driver
  pause                        stops the driver and its worker (as switch.py pause does)
  stop                         ends the run: asks for the closing report, then pauses and starts a driver, which goes
                               straight to it
  fallback                     in the design phase, asks for a fallback Flight Director, then pauses and starts
  status                       what the run is doing; changes nothing
  drive [--foreground]         the driver itself, which start runs; --foreground changes nothing in it, and is what
                               the tests and a person debugging run

While a driver runs, none of them writes state.json. A request reaches the driver as an item in the run folder's inbox,
which it takes up at its next read of it. wait writes only .listener, .outbox.pos and .wait.pos (and holds
.watch.lock, so that wait and watch.py never run together). A delivery by wait, attach's take-over and reply's check
and answer each happen under .session.lock, so that none comes in the middle of another; so does the driver's take-over
of a relay, when a fallback is asked for (stations.rule_fallback_first).

The last line of stdout is the status; earlier lines are notes. A path with a space is in double quotes.
  start   STARTED <pid>                     a driver was started
          RUNNING <pid>                     a driver already runs
          VERSION_MISMATCH <running> <this> the driver that runs is of another plugin version or folder (the two
                                            versions are given); nothing is done
          ERROR DRIVER_DID_NOT_START <log>  the new driver did not record itself within 10 seconds; its output is in
                                            <log>, <RUN_DIR>/logs/driver.log
  wait    the notes are the progress.log milestones since the last wait, as watch.py writes them, and what the driver
          said. It ends at the first of these:
          WATCHING                          another wait, or watch.py, already follows this run
          TAKEN_OVER                        another session has attached
          NOTIFY|RELAY|LANDING|DONE|FATAL <file>, PROMPT <file> <word>..., SWITCH, ERROR <what>
                                            the driver's next message that asks or tells more than a note
          RUNNING                           --batch seconds after the first news (a line worth a turn, or a note of the
                                            driver's), or after --wait quiet seconds (0: no limit); during a usage wait,
                                            after WAIT_HOLD quiet seconds instead, with the time the limit resets
          and, once no driver holds the run and everything it wrote is delivered (what it said last before it
          stopped comes as notes before these, with no batch to wait out):
          STOPPED pending                   a request no driver has read: start one
          STOPPED unattended | STOPPED limit
          IDLE                              it was paused, or what to do next is in what it wrote
          CRASHED <logs/driver.log>         it ended without saying why, or no driver has run
          ERROR UNKNOWN_STOP_REASON <reason>
          and, before it waits, ERROR BAD_SETTING <name>=<value> (allowed <low>..<high>)
  reply   REJECTED <why> when no question is open, it is answered already, or the answer does not fit it (nothing is
          written then); otherwise start's lines
  message QUEUED | REJECTED <why> (a RELAY is open, or the file is not in RELAY_DIR)
  after-limit  QUEUED
  attach  ATTACHED; its notes are DRIVER, STEP and OPEN, as status writes them
  pause   STOPPED <pid> | IDLE | ERROR STILL_RUNNING <pid> (and switch.py pause's other ERROR lines)
  stop    start's lines; or pause's ERROR lines, and then nothing is started
  fallback  REJECTED not in the design phase; otherwise as stop
  status  STATUS; its notes are DRIVER running <pid>|stopped <reason>|crashed|none, STEP <STEP>|none, OPEN <kind of
          the open question>|none, DECK <port> while a deck serves the run, USAGE_WAIT_UNTIL <YYYY-MM-DD HH:MM>
          during a usage wait (local time), and the last 10 lines of the mission log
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
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I drops the script dir from sys.path
sys.path.append(str(HERE.parent / "animation"))
import common  # noqa: E402
import deck  # noqa: E402
import driver  # noqa: E402
import harnesses  # noqa: E402
import runbox  # noqa: E402
import stations  # noqa: E402,F401 - its routes and stations register themselves in driver.py on import
import switch  # noqa: E402
import watch  # noqa: E402
from run_director import quote_path  # noqa: E402

START_WAIT = 10  # seconds start waits for an exiting driver to let go of the run, and then for its own to record itself
POLL = 0.1
DRIVER_LOG_LIMIT = 5 * 1024 * 1024  # a larger driver.log is set aside as driver.log.1 before a driver starts
DECK_IDLE_EXIT = 3600  # the idle exit, in seconds, of the deck start starts (play.py --idle-exit)
TICK = 0.5  # seconds between wait's looks at the run
BEAT_EVERY = 5  # seconds between wait's beats in .listener
FILE_KINDS = ("NOTIFY", "RELAY", "PROMPT", "LANDING", "DONE", "FATAL")  # their first argument is a file's path
ANSWER_WITH = {"RELAY": "--file", "PROMPT": "--word", "LANDING": "--landed"}  # how reply answers each question
LANDED = re.compile(r"pr=\S+|merged-local|kept")  # one result of reply --landed, after <repo>: in a multi-repo run


def read_state(state_path):
    """The run's state as a dict; {} when it cannot be read."""
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def driver_free(run_dir):
    """Whether nobody holds the run. Only the lock says so: the kernel releases it when its holder ends."""
    return switch.lock_free(run_dir / ".driver.lock")


def one_line(text):
    return " ".join(str(text).splitlines())


def session_label():
    """The label a request carries, for the record only: the harness whose session ran this command, and the process id
    of what ran it. Nothing is decided by it."""
    return f"{harnesses.session_evidence()[0] or 'unknown'}:{os.getppid()}"


def session_lock(run_dir):
    """The lock a session command holds while it checks and writes what another may be changing at the same moment: a
    wait's delivery and attach's take-over, so that an attach comes wholly before a delivery or after it; and a
    reply's check and its answer, so that two replies at the same moment answer a question once. The driver takes it
    too, when a fallback takes a relay over (stations.rule_fallback_first)."""
    return common._FileLock(run_dir / runbox.SESSION_LOCK)


# ---------------------------------------------------------------- start

def start(state_path):
    """Start a driver unless one runs, and then the run's deck unless one serves it: the driver's status line."""
    status = start_driver(state_path)
    if status.split()[0] in ("STARTED", "RUNNING"):
        start_deck(state_path.parent)
    return status


def start_driver(state_path):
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


def start_deck(run_dir):
    """Start the run's deck, detached, unless one serves the run. Whatever fails is let be: a run never waits on its
    deck."""
    with contextlib.suppress(Exception):
        if deck_port(run_dir) is None:
            detached([sys.executable, "-I", str(HERE.parent / "animation" / "play.py"), "--deck", str(run_dir),
                      "--idle-exit", str(DECK_IDLE_EXIT)], run_dir / "logs" / "deck.log")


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


# ---------------------------------------------------------------- wait

def wait_position(run_dir):
    """Where the last wait stopped reading progress.log, and whether this is the first read: (offset, first)."""
    position = watch.read_json(run_dir / ".wait.pos")
    offset = position.get("offset") if isinstance(position, dict) else None
    return (offset, False) if type(offset) is int and offset >= 0 else (0, True)


def usage_reset(state, form="%H:%M"):
    """When the open usage-limit wait ends, as local time in this form; None when none is open or its time cannot be
    read."""
    until = state.get("USAGE_WAIT_UNTIL")
    if not until:
        return None
    try:
        return time.strftime(form, time.localtime(float(until)))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def progress_notes(run_dir, lines, first, wait, woke, ended=False, quiet=False):
    """The notes for the progress.log lines a wait read, as watch.py writes them: a header saying why it ends, and a
    bullet for each milestone, at most watch.BACKLOG of them on a first read. A quiet check-in adds the worker's
    latest line, as a sign of life."""
    keep = {i for i, line in enumerate(lines) if watch.shows(line)}
    if quiet:
        said = [i for i, line in enumerate(lines) if watch.SAYS.search(line)]
        other = [i for i in range(len(lines)) if i not in keep]
        keep.update((said or other)[-1:])
    shown = [line for i, line in enumerate(lines) if i in keep]
    if not shown:
        return [f"**Still running (nothing new in progress.log for {wait / 60:g} minutes)**"] if quiet else []
    notes = [watch.format_header(shown, ended, woke, wait)]  # chosen from every note, before a backlog is cut
    if first and len(shown) > watch.BACKLOG:
        notes.append(f"- ({len(shown) - watch.BACKLOG} earlier lines left out)")
        shown = shown[-watch.BACKLOG:]
    return notes + [watch.format_line(line, run_dir) for line in shown]


def said_by(items):
    """The notes for the driver's SAY items."""
    return [" ".join(item.get("args") or []) for item in items]


def status_line(item):
    """wait's status line for an outbox item other than a SAY: its kind and what it carries."""
    kind, args = item["kind"], [str(a) for a in item.get("args") or []]
    if kind in FILE_KINDS and args:
        args = [quote_path(args[0]), *args[1:]]
    return one_line(" ".join([kind, *args]))


def stopped_status(state_path):
    """wait's status once no driver holds the run and everything it wrote is delivered."""
    run_dir = state_path.parent
    if runbox.inbox_after(run_dir, driver.inbox_pos(read_state(state_path))):
        return "STOPPED pending"
    record = runbox.read_driver(run_dir) or {}
    if record.get("state") != "stopped":  # no record, or one that says running: it ended without saying why
        return f"CRASHED {quote_path(str(run_dir / 'logs' / 'driver.log'))}"
    reason = record.get("reason")
    if reason in ("unattended", "limit"):
        return f"STOPPED {reason}"
    if reason in ("paused", "needs-user", "done", "error", "fatal"):  # what it asked or told has been delivered
        return "IDLE"
    return one_line(f"ERROR UNKNOWN_STOP_REASON {reason}")


def deliver(run_dir, generation, lines, offset, item=None):
    """Print what a wait ends with and record it as delivered: how far progress.log was read, and the number of the
    last outbox item shown. When a session has attached since this wait began, all of it is left to that session,
    and this one is told TAKEN_OVER."""
    with session_lock(run_dir):
        if runbox.read_listener(run_dir)["gen"] > generation:
            print("TAKEN_OVER", flush=True)
            return
        print("\n".join(lines), flush=True)
        # Recorded only once printed: a wait the harness stops in between is shown the same again, and nothing is lost.
        if item is not None:
            runbox.set_outbox_pos(run_dir, item)
        watch.write_json(run_dir / ".wait.pos", {"offset": offset})


def listen(state_path, generation, wait, batch):
    """Wait until one of wait's endings (see the module text) holds, then print it with its notes. generation: the
    listener's when this wait started."""
    run_dir = state_path.parent
    start, beaten = time.monotonic(), None
    offset, first = wait_position(run_dir)
    lines, woke = [], None
    while True:
        # Only attach raises the generation. A lower one is an unreadable .listener, which reads as 0: no take-over.
        if runbox.read_listener(run_dir)["gen"] > generation:
            print("TAKEN_OVER", flush=True)
            return
        now = time.monotonic()
        if beaten is None or now - beaten >= BEAT_EVERY:
            runbox.beat(run_dir)
            beaten = now
        free = driver_free(run_dir)  # looked at first: all that a driver which has ended wrote is there to read then
        new, offset = watch.new_lines(run_dir / "progress.log", offset)
        lines += new
        items = runbox.outbox_after(run_dir, runbox.outbox_pos(run_dir))
        if woke is None and (items or any(watch.wakes(line) for line in new)):
            woke = now
        asked = next((i for i, item in enumerate(items) if item["kind"] != "SAY"), None)
        if asked is not None:
            notes = progress_notes(run_dir, lines, first, wait, woke)
            ending = [*said_by(items[:asked]), status_line(items[asked])]
            deliver(run_dir, generation, notes + ending, offset, items[asked]["n"])
            return
        if free:
            # Everything a driver that has ended wrote is in items, and they are all SAY: nothing more can follow them,
            # so what it said last comes with its stop at once, not after a batch that would end with RUNNING.
            status = stopped_status(state_path)
            if driver_free(run_dir):  # no driver has started meanwhile, which would make that status wrong
                notes = progress_notes(run_dir, lines, first, wait, woke, ended=True)
                deliver(run_dir, generation, [*notes, *said_by(items), status], offset,
                        items[-1]["n"] if items else None)
                return
        if woke is not None and now - woke >= batch:
            notes = progress_notes(run_dir, lines, first, wait, woke)
            ending = [*said_by(items), "RUNNING"]
            deliver(run_dir, generation, notes + ending, offset, items[-1]["n"] if items else None)
            return
        if woke is None:
            state = read_state(state_path)
            reset = usage_reset(state)
            # During a usage wait the session is left waiting longer: it may be unable to take a turn until the limit
            # it shares has reset.
            quiet_for = runbox.setting("WAIT_HOLD", state) if reset else wait
            if quiet_for > 0 and now - start >= quiet_for:
                notes = progress_notes(run_dir, lines, first, quiet_for, None, quiet=not reset)
                if reset:
                    notes.append(f"Waiting for the usage limit to reset at {reset}.")
                deliver(run_dir, generation, [*notes, "RUNNING"], offset)
                return
        time.sleep(TICK)


# ---------------------------------------------------------------- reply

class Rejected(Exception):
    """reply does not take the answer it was given; the message says why."""


def relay_file(state, given):
    """The whole path of the file the session wrote in the run's relay folder, or None when given names none."""
    relay = state.get("RELAY_DIR")
    path = Path(given).resolve()
    return str(path) if relay and path.parent == Path(relay).resolve() and path.is_file() else None


def not_in_relay(given):
    return one_line(f"not a file in the run's relay folder: {quote_path(given)}")


def checked_answer(state_path, ns):
    """What reply was given, checked against the open question: (the question, the request's kind, its args). A relay
    that a fallback took over (the driver's taken-over item answers it) has no conversation waiting for an answer, so
    the file the user gives for it is a message, which the fallback Flight Director takes up; a word or a landing
    result answers nothing that is open."""
    run_dir = state_path.parent
    question = driver.newest_question(run_dir)  # an older one still unanswered was given up
    if question is None:
        raise Rejected("no question is open")
    answer = runbox.answer_for(run_dir, question["n"])
    taken_over = answer is not None and answer["kind"] == "taken-over"
    if answer is not None and not taken_over:
        raise Rejected("the question is answered already")
    option = "--file" if ns.file is not None else "--word" if ns.word is not None else "--landed"
    if taken_over and option != "--file":
        raise Rejected("no question is open")
    wanted = ANSWER_WITH[question["kind"]]
    if option != wanted:
        raise Rejected(f"the open question is a {question['kind']}: answer it with reply {wanted}")
    if option == "--file":
        path = relay_file(read_state(state_path), ns.file)
        if path is None:
            raise Rejected(not_in_relay(ns.file))
        return question, "message" if taken_over else "reply-file", [path]
    if option == "--word":
        words = (question.get("args") or [])[1:]  # after the prompt's file
        if ns.word not in words:
            raise Rejected(f"'{ns.word}' is not one of the words: {' '.join(words)}")
        return question, "reply-word", [ns.word]
    repos = common.Run(state_path).repos
    for result in ns.landed:
        repo, _, outcome = result.partition(":") if repos else ("", "", result)
        if (repos and repo not in repos) or not LANDED.fullmatch(outcome):
            form = f"<repo>:<result> for one of {' '.join(repos)}" if repos else "<result>"
            raise Rejected(f"{result} is not {form}, where <result> is pr=<url>, merged-local or kept")
    return question, "landed", ns.landed


# ---------------------------------------------------------------- the commands: each returns the lines to print

def cmd_start(state_path, ns):
    return [start(state_path)]


def cmd_wait(state_path, ns):
    runbox.check_settings(read_state(state_path))
    # Read before waiting for the lock: an attach while this wait waits its turn takes it over, as one later does.
    generation = runbox.read_listener(state_path.parent)["gen"]
    with (state_path.parent / ".watch.lock").open("a+", encoding="utf-8") as lock:
        if not watch.take_lock(lock):
            return ["WATCHING"]
        listen(state_path, generation, ns.wait, ns.batch)
    return []  # listen has printed its lines, as it recorded them delivered


def cmd_reply(state_path, ns):
    run_dir = state_path.parent
    label = session_label()
    try:
        with session_lock(run_dir):
            question, kind, args = checked_answer(state_path, ns)
            # A message answers nothing: the relay it was given for was taken over already.
            runbox.request(run_dir, kind, args, session=label, answers=None if kind == "message" else question["n"])
    except Rejected as why:
        return [one_line(f"REJECTED {why}")]
    return [start(state_path)]


def cmd_message(state_path, ns):
    run_dir = state_path.parent
    question = driver.open_question(run_dir)
    if question is not None and question["kind"] == "RELAY":
        return ["REJECTED a RELAY is open: answer it with reply --file"]
    path = relay_file(read_state(state_path), ns.file)
    if path is None:
        return [f"REJECTED {not_in_relay(ns.file)}"]
    runbox.request(run_dir, "message", [path], session=session_label())
    return ["QUEUED"]


def cmd_after_limit(state_path, ns):
    runbox.request(state_path.parent, "after-limit", [ns.value], session=session_label())
    return ["QUEUED"]


def cmd_attach(state_path, ns):
    run_dir = state_path.parent
    label = session_label()
    with session_lock(run_dir):
        question = driver.open_question(run_dir)  # read first: a bad record then leaves everything as it was
        runbox.bump_generation(run_dir)  # with a beat; the wait of the session that followed the run ends, TAKEN_OVER
        runbox.request(run_dir, "attach", session=label)
        if question is not None and runbox.outbox_pos(run_dir) >= question["n"]:
            runbox.set_outbox_pos(run_dir, question["n"] - 1)  # back to just before it: nothing unshown is skipped
    return [*describe(state_path), "ATTACHED"]


def cmd_pause(state_path, ns):
    return [switch.pause(state_path)[1]]


def pause_and_start(state_path):
    """Stop the driver that runs, if any, then start one, which takes up the request just written."""
    code, line = switch.pause(state_path)
    return [start(state_path)] if code == 0 else [line]


def cmd_stop(state_path, ns):
    runbox.request(state_path.parent, "stop", session=session_label())
    return pause_and_start(state_path)


def cmd_fallback(state_path, ns):
    if read_state(state_path).get("PHASE") != "design":
        return ["REJECTED not in the design phase"]
    runbox.request(state_path.parent, "fallback", session=session_label())
    return pause_and_start(state_path)


def cmd_status(state_path, ns):
    run_dir = state_path.parent
    state = read_state(state_path)
    lines = describe(state_path)
    port = deck_port(run_dir)
    if port is not None:
        lines.append(f"DECK {port}")
    if state.get("USAGE_WAIT_UNTIL"):
        until = usage_reset(state, "%Y-%m-%d %H:%M") or one_line(state["USAGE_WAIT_UNTIL"])
        lines.append(f"USAGE_WAIT_UNTIL {until}")
    mission_log = run_dir / "mission-log.md"
    if mission_log.is_file():
        lines += mission_log.read_text(encoding="utf-8", errors="replace").splitlines()[-10:]
    return [*lines, "STATUS"]


COMMANDS = {"start": cmd_start, "wait": cmd_wait, "reply": cmd_reply, "message": cmd_message,
            "after-limit": cmd_after_limit, "attach": cmd_attach, "pause": cmd_pause, "stop": cmd_stop,
            "fallback": cmd_fallback, "status": cmd_status}


def parser():
    ap = argparse.ArgumentParser(prog="autopilot.py")
    sub = ap.add_subparsers(dest="command", required=True)
    commands = {name: sub.add_parser(name) for name in [*COMMANDS, "drive"]}
    for command in commands.values():
        command.add_argument("--state", required=True)
    commands["wait"].add_argument("--wait", type=float, default=300)
    commands["wait"].add_argument("--batch", type=float, default=20)
    answer = commands["reply"].add_mutually_exclusive_group(required=True)
    answer.add_argument("--file")
    answer.add_argument("--word")
    answer.add_argument("--landed", nargs="+", metavar="RESULT")
    commands["message"].add_argument("--file", required=True)
    commands["after-limit"].add_argument("value", choices=("continue", "stop"))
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
    except runbox.BadSetting as bad:
        lines = [str(bad)]
    if lines:
        print("\n".join(lines), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
