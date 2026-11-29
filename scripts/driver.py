"""The driver: the one long-lived process that carries a run from one stop to the next.

A library: `python3 -I autopilot.py drive --state <RUN_DIR>/state.json` runs it. Driver.run is the driver's whole
life. It holds the run (common.hold_run), then goes where the run is (Driver.where) until something raises Stop, and
records why in driver.json. It talks to the session only through the run folder's records (runbox.py).

Driver.where does the first of these that holds (references/driver.md): a stop; the test launch after a switch, an
attach or an adoption; a requested fallback that may go ahead of an open relay (stations.rule_fallback_first); an open
question; a 1.6.0 run's usage-limit prompt, or a relay no outbox item carries; a usage wait; a saved Flight Director
result; a requested fallback; a waiting message (not before a loop held back for an owed test launch, below, has run
again); else the station of STEP. Before the task loop starts a task, Driver.message_waits
(common.yield_hook) reads the inbox, and the loop yields while a message waits. A route that goes on into the task loop
or the final checks hands that call to Driver.then, which makes it once the calls that led there have returned, so that
a run's loop calls never pile up on Python's stack.

Stop reasons (runbox.STOP_REASONS), recorded in driver.json:
  needs-user  it asked the user something, or a question is still unanswered
  done        the run is over
  paused      it received SIGTERM, SIGINT or SIGHUP; its worker was stopped first
  unattended  no session was listening when a worker was due to start
  limit       the step a usage limit interrupted is finished, and the run is to stop there
  error       it emitted ERROR
  fatal       it emitted FATAL

Before any worker starts, Driver.launch_decision (common.launch_hook) reads the inbox and then, in this order: a stop
was asked for, so the report station is next; LIMIT_RETRY is "launch", so the worker, the retry of the step a usage
limit interrupted, starts whether or not anyone listens; LIMIT_RETRY is "stop", so it stops as limit; no session has
listened for LISTEN_GRACE seconds, so it stops as unattended; the test launch the run owes (RESUME_PROBE_OWED) is due,
so the worker is held back (a Halt, PROBE_OWED, that ends no driver) and the loop call ends there, for rule 2 to make
the launch before the loop runs again from where it stopped; otherwise the worker starts. While the report is written
for a stop, the first row, the limit's stop and the owed launch do not hold its workers back. The owed launch also never
holds back a test launch of the driver's own, nor the retry the user asks for at a usage prompt; and before a Flight
Director call, or a loop call that takes an answer to a worker's question, which would lose or repeat what they carry if
held back, stations makes the launch first (_owed_launch_first). A worker already running is never stopped by this. A
driver also launches only pairs with a recorded launch style (common.strict_launch).

A usage wait (Driver.wait_out) lasts until USAGE_WAIT_UNTIL, reading the inbox each second, and then retries the call
the limit interrupted (stations.usage decides whether the run waits or asks). A stop request ends it; a signal ends
the driver and leaves it to the next one.

Output: `ERROR RUN_BUSY ...` or `ERROR MISSING_FILE <state>` when it cannot hold the run, and then it writes nothing.
Driver.run always returns 0; everything else is in driver.json and the outbox.

Crashes: a driver that ends without recording why (killed, or the machine stopped) leaves driver.json saying
"running". The next one adds 1 to DRIVER_CRASHES; Driver.settled puts it back to 0. At 2, with no question waiting
and no stop asked for, the driver asks whether to carry on (the prompt "crash") instead of running on.

Questions: the newest outbox item that awaits an answer is the question the run waits on until a driver has handed its
answer on (DELIVERED_ANSWER); an older one still unanswered was given up, since a driver stops at every question it
asks. Whether the inbox has answered it is not enough here: the question stays open until its answer is handed on,
and the moment the inbox answers it is just when that is to be done. An answer goes to PROMPTS[DRIVER_PROMPT] when the driver asked the question itself
(Driver.ask), else to Driver.deliver. An answer may be a `taken-over` item the driver wrote itself when a fallback took
a relay over (stations.rule_fallback_first); it hands nothing on.

State keys it writes: STATE_VERSION; INBOX_POS; PENDING_MESSAGES (the paths of messages not yet sent, separated by
spaces and quoted as shell words, since a run folder's path may contain a space: pending_messages reads them);
AFTER_LIMIT; DRIVER_CRASHES; USAGE_WAIT_UNTIL (cleared when a wait ends or a stop is read), USAGE_AUTO_RETRIES (the
retries after a usage limit that the driver made by itself), USAGE_STEP (cleared once a step settles without a limit)
and LIMIT_RETRY ("launch": let the next worker start, it is the retry; "stop": stop before the one after it); and, for
its own bookkeeping, LISTENER_LABEL (the label of the session that last attached), DRIVER_PROMPT (the name of a
prompt it asked itself), DELIVERED_ANSWER (the number of the last question whose answer it handed on),
RESUME_PROBE_OWED ("yes" from a start that read an attach or adopted the run until the test launch that owes has
passed, stations.rule_test_launch), and STOP_REQUESTED and FALLBACK_REQUESTED (a request read from the inbox that a
driver killed before it acted on it must leave to the next one).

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
PROBE_OWED = "probe-owed"  # the reason of the Halt that holds a worker back for the owed test launch; no driver ends so
TEST_STATIONS = "MISSION_CONTROL_TEST_STATIONS"
BUSY_RETRY = 0.5  # seconds the run may look held before a driver gives up (runbox.driver_pid takes the lock briefly)
CRASH_LIMIT = 2  # crashes in a row, with no settled step between them, at which the user is asked before running on
CRASH_PROMPT = ("The run's driver stopped unexpectedly twice in a row, so it was not started a third time. Its log is "
                "{log}. If this follows every start, your harness may be stopping background processes. Reply "
                '"retry" to start it again, or "stop" to end the run.')

# The first word of STEP, or "report" -> station(driver). A station does one piece of work and returns, or raises Stop.
STATIONS = {}
# The name of a prompt the driver opened itself -> handler(driver, word).
PROMPTS = {}
# (kind of the question, kind of the inbox item that answers it) -> handler(driver, question, answer): where an answer
# to what the Flight Director or a loop asked goes (stations.py fills it).
DELIVERIES = {}
# The DELIVERIES keys whose handler sets DELIVERED_ANSWER itself, once what it hands the answer to has it: an answer held
# back, or stopped on its way, before then is handed on again by the next driver (stations.py fills it).
MARKS_DELIVERED = set()
# A rule of "where the run is" whose work is a station's (stations.py fills it): name -> rule(driver), which returns
# true when it applied and did its work. Without one, the rule does not apply. Three more are station's work asked for
# elsewhere: "keep-conversation", which a driver runs as it starts; "limit-retry", with which wait_out ends; and
# "probe-due" (launch_decision), which only says whether the rule "test-launch" would make the test launch a run owes
# the next time it is tried.
RULES = {}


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


def newest_question(run_dir):
    """The newest outbox item that awaits an answer, answered or not, or None."""
    return next((item for item in reversed(runbox.outbox_after(run_dir, 0)) if item.get("awaits")), None)


def open_question(run_dir):
    """What a session command may answer: the newest question while nothing in the inbox answers it, else None."""
    question = newest_question(run_dir)
    if question is None or runbox.answer_for(run_dir, question["n"]) is not None:
        return None
    return question


def pending_messages(state):
    """The paths in PENDING_MESSAGES, the oldest first."""
    return shlex.split(str(state.get("PENDING_MESSAGES") or ""))


def join_messages(paths):
    """PENDING_MESSAGES for these paths."""
    return " ".join(shlex.quote(str(p)) for p in paths)


def _number(value):
    """A counter or a position from the state; 0 when it has none."""
    return int(value) if str(value or "").isdigit() else 0


def inbox_pos(state):
    """INBOX_POS: the number of the last request a driver has read."""
    return _number(state.get("INBOX_POS"))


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
        self.starting = False  # the driver is starting up: an attach read now owes the run a test launch
        self.reporting = False  # the report station is running because a stop was asked for
        self.probing = False  # a test launch of the driver's own is under way (stations.probe)
        self.retry_asked = False  # the user replied "retry" at the usage prompt, and that retry's worker is still due
        self.loop_held = False  # a loop held back for the owed test launch has not run again yet (rule 11 waits for it)
        self.answers = {}  # an outbox number -> the inbox item that answers it, as read_inbox met them
        self.next_call = None  # (call, its keyword arguments), left to be made once the calls under way return (then)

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
                    while self.next_call is not None:
                        (call, kwargs), self.next_call = self.next_call, None
                        call(self, **kwargs)
                except common.Halt as halt:
                    if halt.reason not in ("stop", PROBE_OWED):
                        raise
                    # A worker was held back as it was about to start. What comes first is the report, when a stop was
                    # read, else the test launch the run owes, which rule 2 makes before the loop runs again.
                    self.loop_held = halt.reason == PROBE_OWED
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
        previous = runbox.read_driver(self.run_dir)
        if previous is not None and previous.get("state") == "running":  # it ended without saying why
            self.state().incr("DRIVER_CRASHES")
        if self.state().get("STATE_VERSION") is None:
            self.state().set(STATE_VERSION=STATE_VERSION, RESUME_PROBE_OWED="yes")  # an adopted 1.6.0 run
        # Before this driver starts any worker: a worker's start drops the conversation an unsettled one left.
        self._rule("keep-conversation")
        # This record replaces the one in which the driver before this one said why it stopped, and an interrupted
        # round is told why it was (run_task.interrupted_why), so the reason is kept. A driver that died gave none.
        stopped = previous is not None and previous.get("state") == "stopped"
        runbox.write_driver(self.run_dir, **identity, state="running", reason="", detail="",
                            previous_reason=(previous.get("reason") or "") if stopped else "")
        common.launch_hook, common.strict_launch = self.launch_decision, True
        common.yield_hook = self.message_waits
        self.starting = True
        try:
            self.read_inbox()
        finally:
            self.starting = False
        # A stop asked for meanwhile goes to the report instead (rule 1): asked, the question would only end in it.
        if _number(self.state().get("DRIVER_CRASHES")) >= CRASH_LIMIT and self._waiting_question() is None \
                and not self.stop_requested:
            self.ask("crash", CRASH_PROMPT.format(log=self.run_dir / "logs" / "driver.log"), ["retry", "stop"])
        seam = os.environ.get(TEST_STATIONS)
        if seam:
            runpy.run_path(seam, init_globals={"driver": sys.modules[__name__]})

    # -- the run and its records

    def state(self):
        """The run's state as it is now."""
        return common.Run(self.state_path)

    def emit(self, kind, *args):
        """Write the next outbox item and return its number."""
        if kind in runbox.AWAITING_KINDS:
            # This question is not one the driver asked itself: a prompt of its own, given up, takes no answer to it.
            # And a stop for the user comes before the one a retry after a usage limit left for the next worker.
            self.state().set(DRIVER_PROMPT=None, LIMIT_RETRY=None)
        return runbox.emit(self.run_dir, kind, *args)

    def say(self, text):
        """A line for the user that asks nothing."""
        self.emit("SAY", text)

    def ask(self, name, text, words):
        """Ask a question of the driver's own and stop: PROMPTS[name] gets the word the user replies."""
        r = self.state()
        path = common.write_prompt(r, text)
        # Before the question: a driver killed between the two asks it again. LIMIT_RETRY goes as in emit.
        r.set(DRIVER_PROMPT=name, LIMIT_RETRY=None)
        runbox.emit(self.run_dir, "PROMPT", str(path), *words)  # not self.emit, which drops DRIVER_PROMPT
        raise Stop("needs-user")

    def settled(self, limited=False, stopped=False):
        """A step settled: a loop or a Flight Director call returned a status other than ERROR. Unless that status is
        a usage limit (limited), the step completed, so the retries counted against it are done with. So is the limit
        that interrupted it (USAGE_STEP), which run_task.interrupted_why gives as the reason a round was interrupted,
        unless the user left the step unfinished at a prompt (stopped: a pause or a switch there): its round is still
        to be told it stopped for that limit."""
        done = {} if limited else {"USAGE_AUTO_RETRIES": 0}
        if not (limited or stopped):
            done["USAGE_STEP"] = None
        self.state().set(DRIVER_CRASHES=0, **done)

    def wait_out(self):
        """Wait until USAGE_WAIT_UNTIL, then retry the call a usage limit interrupted (USAGE_RETRY_CALL), on the same
        pair. It returns early when a stop was asked for. A driver that is paused or killed here leaves
        USAGE_WAIT_UNTIL, and the next one waits out the rest. A stop read while the report is already being written
        for one does not end the report's own wait."""
        while True:
            left = _number(self.state().get("USAGE_WAIT_UNTIL")) - self.clock()
            if left <= 0:
                break
            time.sleep(min(1.0, left))  # short ticks, so that a request is read soon after it is written
            self.read_inbox()
            if self.stop_requested and not self.reporting:
                return
        r = self.state()
        # In one write: a driver killed before it still waits, and one killed after it lets one worker start (row 2 of
        # launch_decision), which is the retry.
        r.set(USAGE_WAIT_UNTIL=None, USAGE_AUTO_RETRIES=_number(r.get("USAGE_AUTO_RETRIES")) + 1,
              LIMIT_RETRY="launch")
        r.log(f"usage limit on {r.get('USAGE_PAIR', '')}: retrying")
        self._rule("limit-retry")

    # -- the requests

    def read_inbox(self):
        """Apply every request written since the last read, in order."""
        try:
            items = runbox.inbox_after(self.run_dir, inbox_pos(self.state()))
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
            if self.starting:
                # In the same write as INBOX_POS: the test launch may be due only after a usage wait, by which time
                # this driver may be gone. An attach read later owes none: the run's pairs launch under the harness
                # versions this driver started with.
                changes["RESUME_PROBE_OWED"] = "yes"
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
            if not self.reporting:
                # A usage wait, and what its retry left for the next worker, are over: the report is next.
                changes.update(USAGE_WAIT_UNTIL=None, LIMIT_RETRY=None)
        elif kind == "fallback":
            changes["FALLBACK_REQUESTED"] = "yes"
        elif kind == "taken-over":
            # Written by the driver itself when a fallback took a relay over (stations.rule_fallback_first), and the
            # relay already counts as answered (DELIVERED_ANSWER); or by switch.py for the driver's usage prompt, which
            # _hand_on then closes. Reading it only moves INBOX_POS.
            pass
        r.set(**changes)

    def _record_hand_over(self, r, old, new):
        picks = " ".join(f"{role.lower()}={r.get(f'ROLE_{role}')}" for role in ("DIRECTOR", "SAFETY", "CREW"))
        with (self.run_dir / "handovers.md").open("a", encoding="utf-8") as f:
            f.write(_one_line(f"{_now_iso()} {old} -> {new}; {picks}; STEP={r.get('STEP', '')}") + "\n")
        # Not in progress.log: a session label means nothing to the user there, and the line would wake wait.

    # -- before a worker starts

    def launch_decision(self, label):
        """common.launch_hook: whether the worker a loop is about to start may start. It raises Halt, never Stop,
        because it runs inside a loop, where a Stop would be taken for a failed worker. The first of these that holds
        decides: a stop was asked for (the report is next); LIMIT_RETRY is "launch" (the retry of the step a usage
        limit interrupted starts, listener or not); LIMIT_RETRY is "stop" (it stops as limit); no session has listened
        for LISTEN_GRACE seconds (it stops as unattended); the test launch the run owes is due and this is no retry the
        user asked for (it is held back with PROBE_OWED, so that the launch comes before it, the next worker after the
        retry the launch was put off for); otherwise it starts."""
        retrying, self.retry_asked = self.retry_asked, False  # the user's retry is this worker, whatever is decided
        try:
            self.read_inbox()
        except Stop as stop:
            raise common.Halt(stop.reason) from None
        if self.stop_requested and not self.reporting:
            raise common.Halt("stop")
        r = self.state()
        if r.get("LIMIT_RETRY") == "launch":
            # The retry of the step a usage limit interrupted starts whether or not a session is listening. With the
            # switch off (AFTER_LIMIT, "stop" unless the user set "continue") no worker is to follow it, except in the
            # report a stop asked for, which no limit's stop is to cut off.
            # The limit no longer stops the step once its retry runs (USAGE_STEP, run_task.interrupted_why): this
            # worker paused or killed mid-run was stopped by that, and a limit it meets records itself again.
            r.set(LIMIT_RETRY=None if self.reporting or r.get("AFTER_LIMIT") == "continue" else "stop", USAGE_STEP=None)
            return
        if r.get("LIMIT_RETRY") == "stop":
            r.set(LIMIT_RETRY=None)  # continuing the run after this stop starts the worker that was due
            # While reporting, this is left over from a retry that came before the run asked itself to stop (a loop's
            # or the Flight Director's STOP, a prompt's "stop"): the stop wins, and the rows below still apply.
            if not self.reporting:
                raise common.Halt("limit")
        unheard = self._unheard()
        if unheard:
            silent, beat, grace = unheard
            minutes = int((silent if beat > 0 else grace) // 60)  # no beat at all says nothing about how long
            self.state().log(f"driver stopped: no session has listened for {max(1, minutes)} minutes")
            raise common.Halt("unattended")
        if not retrying and self._probe_due():
            # The loop call ends here (_drive), rule 2 makes the launch, and the loop then runs again from where it
            # stopped, as after a crash there. The user's retry comes first, as the driver's own does (row 2).
            raise common.Halt(PROBE_OWED)
        if retrying:
            r.set(USAGE_STEP=None)  # as for the driver's own retry (row 2)

    def holds_for_probe(self):
        """Whether launch_decision would hold the next worker back for the owed test launch: none of the rows before
        that one applies to it, and it is not the retry the user asked for."""
        return not self.retry_asked and self._probe_due() and not self.stop_requested \
            and self.state().get("LIMIT_RETRY") is None and not self._unheard()

    def _probe_due(self):
        """Whether the test launch a run owes comes before its next worker: rule 2 would make it the next time the
        driver looks where the run is, and the worker is neither one of a stop's report nor one of a test launch of the
        driver's own. Those would be held back for ever: rule 1 comes before rule 2, and rule 2 starts that launch."""
        return not (self.reporting or self.probing) and self._rule("probe-due")

    def _unheard(self):
        """(seconds since the last beat, that beat, LISTEN_GRACE) when no session has listened for longer than
        LISTEN_GRACE, else None."""
        beat = runbox.read_listener(self.run_dir)["beat"]
        grace = runbox.setting("LISTEN_GRACE", self.state().s)
        silent = self.clock() - beat
        return (silent, beat, grace) if silent > grace else None

    def message_waits(self):
        """common.yield_hook: whether the task loop is to yield before it starts a task, because a message waits for
        the Flight Director. It reads the inbox first, so that a message that came after the last worker of the task
        before started is still sent before the next. Like launch_decision it raises Halt, never Stop."""
        try:
            self.read_inbox()
        except Stop as stop:
            raise common.Halt(stop.reason) from None
        return bool(pending_messages(self.state()))

    # -- where the run is

    def then(self, call, **kwargs):
        """Make call(self, **kwargs) once the calls under way have returned (_drive), before the driver reads the inbox
        or looks where the run is again. A route that goes on into a loop hands that call over here, as the last thing
        it does (there is room for one): made from inside the calls that led to it, each loop call would start deeper in
        the stack, until a long run's reached Python's limit."""
        self.next_call = (call, kwargs)

    def where(self):
        """Do the first thing the run is waiting for. The rules are tried in this order."""
        if self.stop_requested:
            self._report()
            return
        if self._rule("test-launch"):
            return
        if self._rule("fallback-first"):
            return
        question = self._waiting_question()
        if question is not None:
            answer = self._answer_to(question)
            if answer is None:
                raise Stop("needs-user")  # nothing is emitted again: attach shows it to a session that continues
            self._hand_on(question, answer)
            return
        if self._rule("old-usage-prompt"):
            return
        self._show_open_relay()
        if self.state().get("USAGE_WAIT_UNTIL"):
            self.wait_out()
            return
        if self._rule("saved-result") or self._rule("fallback") or self._rule("message"):
            return
        step = str(self.state().get("STEP", ""))
        words = step.split()
        station = STATIONS.get(words[0]) if words else None
        if station is None:
            self._unrouted(f"state STEP={step}")
        self.loop_held = False  # the station runs the loop again
        station(self)

    def _rule(self, name):
        rule = RULES.get(name)
        return bool(rule and rule(self))

    def _show_open_relay(self):
        """A relay the state holds open that no outbox item carries, one a 1.6.0 session was showing, is shown."""
        relay = self.state().get("OPEN_RELAY")
        if relay and not any(item["kind"] == "RELAY" and item.get("args") == [relay]
                             for item in runbox.outbox_after(self.run_dir, 0)):
            self.emit("RELAY", relay)
            raise Stop("needs-user")

    def _waiting_question(self):
        """The question the run waits on (see "Questions" above), or None."""
        question = newest_question(self.run_dir)
        if question is None or question["n"] <= _number(self.state().get("DELIVERED_ANSWER")):
            return None
        return question

    def _answer_to(self, question):
        """The answer to hand on: one this driver read, or one a driver before it read (INBOX_POS is past it) and was
        stopped or killed before it handed on. One no driver has read yet waits for the next read: the session is told
        STOPPED pending and starts a driver again."""
        answer = self.answers.get(question["n"])
        if answer is None:
            answer = runbox.answer_for(self.run_dir, question["n"])
            if answer is not None and answer["n"] > inbox_pos(self.state()):
                return None
        return answer

    def _hand_on(self, question, answer):
        r = self.state()
        name = r.get("DRIVER_PROMPT") if question["kind"] == "PROMPT" else None
        if name or (question["kind"], answer["kind"]) not in MARKS_DELIVERED:
            r.set(DELIVERED_ANSWER=question["n"], **({"DRIVER_PROMPT": None} if name else {}))
        if not name:
            self.deliver(question, answer)
            return
        if answer["kind"] == "taken-over":
            # switch.py answered the driver's usage prompt when the user switched picks instead of replying: the switch
            # did what the reply "switch" asks for, and the run carries on from where it is.
            return
        handler = PROMPTS.get(name)
        if handler is None:
            self._unrouted(f"prompt {name}")
        handler(self, (answer.get("args") or [""])[0])

    def deliver(self, question, answer):
        """Hand an answer to what the Flight Director or a loop asked (DELIVERIES)."""
        handler = DELIVERIES.get((question["kind"], answer["kind"]))
        if handler is None:
            self._unrouted(f"answer {question['kind']}")
        handler(self, question, answer)

    def _report(self):
        """The report station, for a run that was asked to stop. While it runs, its own workers may start: the report
        is what the stop asks for. The request is done with once the report ends the run or asks the user something;
        a driver that stops for anything else comes back to the report."""
        station = STATIONS.get("report")
        if station is None:
            self._unrouted("state report")
        self.reporting = True
        try:
            if self.state().get("USAGE_WAIT_UNTIL"):  # the report met a limit, and its driver did not see the wait out
                self.wait_out()
            else:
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


def _crash_answered(d, word):
    """The answer to the prompt "crash": run on, or end the run."""
    if word == "retry":
        d.state().set(DRIVER_CRASHES=0)
    elif word == "stop":
        d.stop_requested = True
    else:
        d._unrouted(f"prompt crash {word}")


PROMPTS["crash"] = _crash_answered
