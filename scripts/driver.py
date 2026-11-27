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

Output: `ERROR RUN_BUSY ...` or `ERROR MISSING_FILE <state>` when it cannot hold the run, and then it writes nothing.
Driver.run always returns 0; everything else is in driver.json and the outbox.

State keys it writes: STATE_VERSION.

For tests only: when MISSION_CONTROL_TEST_STATIONS names a Python file, Driver.run runs it with runpy.run_path before
it first looks where the run is, with this module as the global `driver`, so that a test can register stations in a
driver that runs as a process of its own (python3 -I ignores PYTHONPATH, so nothing else reaches one). It is unset in
normal use.
"""
import datetime
import json
import os
import runpy
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I drops the script dir from sys.path
import common  # noqa: E402
import runbox  # noqa: E402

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


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _one_line(text):
    return " ".join(str(text).splitlines())


class Driver:
    def __init__(self, state_path, clock=time.time):
        self.state_path = Path(state_path).resolve()
        self.run_dir = self.state_path.parent
        self.clock = clock
        self.adopted = False  # this start adopted a run that no driver had run before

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
        try:
            self._start(identity)
            while True:
                self.where()
        except common.Interrupted:
            raise
        except Stop as stop:
            return stop.reason, stop.detail
        except common.Halt as halt:
            return halt.reason, ""
        except Exception as e:  # noqa: BLE001 - every failure ends in an ERROR item and a recorded reason
            traceback.print_exc()
            return self._failed(common._error_line(e)[len("ERROR "):])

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

    # -- where the run is

    def where(self):
        """Do the first thing the run is waiting for. The rules are tried in this order."""
        if runbox.open_question(self.run_dir) is not None:
            raise Stop("needs-user")  # the session that follows the run has it (attach sees to that)
        step = str(self.state().get("STEP", ""))
        words = step.split()
        station = STATIONS.get(words[0]) if words else None
        if station is None:
            self._unrouted(f"state STEP={step}")
        station(self)

    def _unrouted(self, what):
        """Nothing is guessed: a status or a state with no route stops the driver."""
        raise Stop(*self._failed(_one_line(f"UNROUTED {what}")))
