"""The driver: the one long-lived process that carries a run from one stop to the next.

A library: `python3 -I autopilot.py drive --state <RUN_DIR>/state.json` runs it. Driver.run is the driver's whole
life. It holds the run (common.hold_run), then goes where the run is (Driver.where) until something raises Stop, and
records why in driver.json. It talks to the session only through the run folder's records (runbox.py).

Stop reasons (runbox.STOP_REASONS), recorded in driver.json:
  needs-user  it asked the user something, or a question is still unanswered
  done        the run is over
  paused      it received SIGTERM, SIGINT or SIGHUP; its worker was stopped first
  unattended  no session was listening when a worker was due to start
  limit       the step a usage limit interrupted is finished, and the run is to stop there
  error       it emitted ERROR
  fatal       it emitted FATAL

Before any worker starts, Driver.launch_decision (common.launch_hook) reads the inbox and then, in this order: a stop
was asked for, so the report station is next; no session has listened for LISTEN_GRACE seconds, so it stops as
unattended; otherwise the worker starts. A worker already running is never stopped by this. A driver also launches only
pairs with a recorded launch style (common.strict_launch).

Output: `ERROR RUN_BUSY ...` or `ERROR MISSING_FILE <state>` when it cannot hold the run, and then it writes nothing.
Driver.run always returns 0; everything else is in driver.json and the outbox.

State keys it writes: STATE_VERSION; INBOX_POS; PENDING_MESSAGES (the paths of messages not yet sent, separated by
spaces and quoted as shell words, since a run folder's path may contain a space: pending_messages reads them);
AFTER_LIMIT; LISTENER_LABEL (the label of the session that last attached); and STOP_REQUESTED and FALLBACK_REQUESTED
(a request read from the inbox that a driver killed before it acted on it must leave to the next one).

For tests only: when MISSION_CONTROL_TEST_STATIONS names a Python file, Driver.run runs it with runpy.run_path before
it first looks where the run is, with this module as the global `driver`, so that a test can register stations in a
driver that runs as a process of its own (python3 -I ignores PYTHONPATH, so nothing else reaches one). It is unset in
normal use.
"""
import datetime
import json
import os
import runpy
import shlex
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I drops the script dir from sys.path
import common  # noqa: E402
import runbox  # noqa: E402
from run_director import quote_path  # noqa: E402

STATE_VERSION = 2  # the state of a run a driver has started; a state without it is a 1.6.0 run
TEST_STATIONS = "MISSION_CONTROL_TEST_STATIONS"
BUSY_RETRY = 0.5  # seconds the run may look held before a driver gives up (runbox.driver_pid takes the lock briefly)

# The first word of STEP, or "report" -> station(driver). A station does one piece of work and returns, or raises Stop.
STATIONS = {}
# The name of a prompt the driver opened itself -> handler(driver, word).
PROMPTS = {}


def plugin_root():
    """The folder that holds scripts/."""
    return HERE.parent


def plugin_version():
    """The version in the plugin root's plugin.json; where that file is missing, the first line of VERSION (which
    install.sh writes); "unknown" when neither says."""
    root = plugin_root()
    try:
        return str(json.loads((root / "plugin.json").read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        return (root / "VERSION").read_text(encoding="utf-8").splitlines()[0].strip() or "unknown"
    except (OSError, IndexError):
        return "unknown"


class Stop(Exception):
    """The driver stops: reason is one of runbox.STOP_REASONS."""

    def __init__(self, reason, detail=""):
        if reason not in runbox.STOP_REASONS:
            raise ValueError(f"unknown stop reason {reason!r}")
        super().__init__(reason, detail)
        self.reason, self.detail = reason, detail


def pending_messages(state):
    """The paths in PENDING_MESSAGES, the oldest first."""
    return shlex.split(str(state.get("PENDING_MESSAGES") or ""))


def join_messages(paths):
    """PENDING_MESSAGES for these paths."""
    return " ".join(shlex.quote(str(p)) for p in paths)


def _number(value):
    """A counter or a position from the state; 0 when it has none."""
    return int(value) if str(value or "").isdigit() else 0


def _requested(key, doc):
    """A request kept in the state until it is acted on, as a bool attribute of the driver."""
    def get(self):
        return self.state().get(key) == "yes"

    def set_(self, value):
        self.state().set(**{key: "yes" if value else None})

    return property(get, set_, doc=doc)


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _one_line(text):
    return " ".join(str(text).splitlines())


def _bad_record(bad):
    return f"BAD_RECORD {quote_path(str(bad.path))}"


class Driver:
    stop_requested = _requested("STOP_REQUESTED", "A stop was asked for.")
    fallback_requested = _requested("FALLBACK_REQUESTED", "A fallback Flight Director was asked for.")

    def __init__(self, state_path, clock=time.time):
        self.state_path = Path(state_path).resolve()
        self.run_dir = self.state_path.parent
        self.clock = clock
        self.adopted = False  # this start adopted a run that no driver had run before
        self.attached = False  # an attach request was read: another session may be continuing the run
        self.reporting = False  # the report station is running because a stop was asked for
        self.answers = {}  # an outbox number -> the inbox item that answers it, as read_inbox met them

    # -- the driver's life

    def run(self):
        """The driver's whole life. Always returns 0."""
        deadline = time.monotonic() + BUSY_RETRY
        while True:
            try:
                with common.hold_run(self.state_path):
                    self._life()
            except common.Done as d:  # only taking hold of the run raises it here: _life turns the rest into a stop
                if d.line.startswith("ERROR RUN_BUSY") and time.monotonic() < deadline:
                    time.sleep(0.05)  # whoever only looked at the lock has let go of it again by now
                    continue
                print(d.line, flush=True)
            except common.Interrupted:
                pass  # a signal while taking hold of the run, or after its end was recorded: nothing to add
            return 0

    def _life(self):
        identity = {"pid": os.getpid(), "plugin": plugin_version(), "skill_dir": str(plugin_root()),
                    "started": _now_iso()}
        try:
            try:
                reason, detail = self._drive(identity)
            except common.Interrupted as e:
                reason, detail = "paused", str(e)
            self._record_stop(identity, reason, detail)
        except common.Interrupted as e:  # arrived while the stop was recorded; the handler raises it only once
            self._record_stop(identity, "paused", str(e))

    def _drive(self, identity):
        """Start up, then go where the run is until something stops the driver: (reason, detail)."""
        hooks = common.launch_hook, common.strict_launch, common.yield_hook
        try:
            self._start(identity)
            while True:
                try:
                    self.where()
                except common.Halt as halt:
                    if halt.reason != "stop":
                        raise
                    # A stop was read as a worker was about to start: the next step is the report.
                self.read_inbox()  # a station has returned to the driver
        except common.Interrupted:
            raise
        except Stop as stop:
            return stop.reason, stop.detail
        except common.Halt as halt:
            return halt.reason, ""
        except runbox.BadRecord as bad:
            return self._failed(_bad_record(bad))
        except Exception as e:  # noqa: BLE001 - every failure ends in an ERROR item and a recorded reason
            traceback.print_exc()
            return self._failed(common._error_line(e)[len("ERROR "):])
        finally:
            common.launch_hook, common.strict_launch, common.yield_hook = hooks

    def _failed(self, what):
        self.emit("ERROR", what)
        return "error", what

    def _record_stop(self, identity, reason, detail):
        runbox.write_driver(self.run_dir, **identity, state="stopped", reason=reason, detail=detail)

    def _start(self, identity):
        try:
            runbox.check_settings(self.state().s)
        except runbox.BadSetting as bad:
            raise Stop(*self._failed(str(bad)[len("ERROR "):])) from None
        if self.state().get("STATE_VERSION") is None:
            self.adopted = True
            self.state().set(STATE_VERSION=STATE_VERSION)
        runbox.write_driver(self.run_dir, **identity, state="running", reason="", detail="")
        common.launch_hook, common.strict_launch = self.launch_decision, True
        common.yield_hook = lambda: bool(pending_messages(self.state()))
        self.read_inbox()
        seam = os.environ.get(TEST_STATIONS)
        if seam:
            runpy.run_path(seam, init_globals={"driver": sys.modules[__name__]})

    # -- the run and its records

    def state(self):
        """The run's state as it is now."""
        return common.Run(self.state_path)

    def emit(self, kind, *args):
        """Write the next outbox item and return its number."""
        return runbox.emit(self.run_dir, kind, *args)

    # -- the requests

    def read_inbox(self):
        """Apply every request written since the last read, in order."""
        try:
            items = runbox.inbox_after(self.run_dir, _number(self.state().get("INBOX_POS")))
        except runbox.BadRecord as bad:
            raise Stop(*self._failed(_bad_record(bad))) from None
        for item in items:
            self._apply(item)

    def _apply(self, item):
        """One request. What it changes in the state is written together with INBOX_POS, so a driver killed at any
        moment leaves every request either unread or applied."""
        r = self.state()
        kind, args, changes = item["kind"], item.get("args") or [], {"INBOX_POS": item["n"]}
        if kind == "attach":
            self.attached = True
            label = item.get("session") or ""
            if label != r.get("LISTENER_LABEL"):
                self._record_hand_over(r, r.get("LISTENER_LABEL") or "none", label)
                changes["LISTENER_LABEL"] = label
        elif kind in ("reply-file", "reply-word", "landed"):
            if item.get("answers") is not None:
                self.answers.setdefault(item["answers"], item)  # the first answer counts (runbox.answer_for)
        elif kind == "message":
            changes["PENDING_MESSAGES"] = join_messages([*pending_messages(r), args[0]])
        elif kind == "after-limit":
            changes["AFTER_LIMIT"] = args[0]
        elif kind == "stop":
            changes["STOP_REQUESTED"] = "yes"
        elif kind == "fallback":
            changes["FALLBACK_REQUESTED"] = "yes"
        r.set(**changes)

    def _record_hand_over(self, r, old, new):
        picks = " ".join(f"{role.lower()}={r.get(f'ROLE_{role}')}" for role in ("DIRECTOR", "SAFETY", "CREW"))
        with (self.run_dir / "handovers.md").open("a", encoding="utf-8") as f:
            f.write(_one_line(f"{_now_iso()} {old} -> {new}; {picks}; STEP={r.get('STEP', '')}") + "\n")
        r.log(f"hand-over: {old} -> {new}")

    # -- before a worker starts

    def launch_decision(self, label):
        """common.launch_hook: whether the worker a loop is about to start may start. It raises Halt, never Stop,
        because it runs inside a loop, where a Stop would be taken for a failed worker."""
        try:
            self.read_inbox()
        except Stop as stop:
            raise common.Halt(stop.reason) from None
        if self.stop_requested and not self.reporting:
            raise common.Halt("stop")
        beat = runbox.read_listener(self.run_dir)["beat"]
        grace = runbox.setting("LISTEN_GRACE", self.state().s)
        silent = self.clock() - beat
        if silent > grace:
            minutes = int((silent if beat > 0 else grace) // 60)  # no beat at all says nothing about how long
            self.state().log(f"driver stopped: no session has listened for {max(1, minutes)} minutes")
            raise common.Halt("unattended")

    # -- where the run is

    def where(self):
        """Do the first thing the run is waiting for. The rules are tried in this order."""
        if self.stop_requested:
            self._report()
            return
        if runbox.open_question(self.run_dir) is not None:
            raise Stop("needs-user")  # the session that follows the run has it (attach sees to that)
        step = str(self.state().get("STEP", ""))
        words = step.split()
        station = STATIONS.get(words[0]) if words else None
        if station is None:
            self._unrouted(f"state STEP={step}")
        station(self)

    def _report(self):
        """The report station, for a run that was asked to stop. While it runs, its own workers may start: the report
        is what the stop asks for. The request is done with once the report ends the run or asks the user something;
        a driver that stops for anything else comes back to the report."""
        station = STATIONS.get("report")
        if station is None:
            self._unrouted("state report")
        self.reporting = True
        try:
            station(self)
        except Stop as stop:
            if stop.reason in ("done", "needs-user"):
                self.stop_requested = False
            raise
        finally:
            self.reporting = False

    def _unrouted(self, what):
        """Nothing is guessed: a status or a state with no route stops the driver."""
        raise Stop(*self._failed(_one_line(f"UNROUTED {what}")))
