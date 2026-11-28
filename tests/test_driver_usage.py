"""Tests for how the driver handles a usage limit: the wait for its reset and the retry of the interrupted step, the
switch that says what the run does after it (AFTER_LIMIT), the cases where it asks, and waits that are stopped or
outlive their driver. A known reset time comes from the fake Claude CLI: an overloaded service, whose reset is
OVERLOAD_RETRY_SECONDS after the worker ran, or a rate_limit_event. Run: bash tests/run_all.sh"""
import json
import os
import signal
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

import test_driver_run  # its RunBase: a DriverBase run in execution, with the driver's own stations
from driver_helpers import SCRIPTS
from helpers import SKILL

sys.path.insert(0, str(SCRIPTS))
import common  # noqa: E402
import driver  # noqa: E402
import probe  # noqa: E402
import runbox  # noqa: E402
import stations  # noqa: E402

FAKE_CLAUDE = SKILL / "tests" / "fake_claude.py"
CATALOG_MULTI = SKILL / "tests" / "fixtures" / "catalog_multi.json"
PAIR = "claude:opus@high"
SAID = ('Usage limit on {pair}. The run waits until {at} and then finishes the interrupted step. Say "capcom: switch" '
        'to change the picks instead.')
# An overloaded service: the adapter gives it a reset time OVERLOAD_RETRY_SECONDS after the worker ran.
OVERLOADED = {"do": "response", "raw_stderr": "API Error: overloaded_error", "rc": 1}


def hhmm(epoch):
    return time.strftime("%H:%M", time.localtime(epoch))


class UsageBase(test_driver_run.RunBase):
    """RunBase with the Crew of both tasks on the Claude fake, whose limits can name their reset time. The final
    checks are stood in for: reaching them ends the run."""

    def setUp(self):
        super().setUp()
        wrapper = self.tmp / "fake-claude"
        wrapper.write_text(f'#!/bin/sh\n"{sys.executable}" -I "{FAKE_CLAUDE}" "$@"\nexit $?\n', encoding="utf-8")
        wrapper.chmod(0o755)
        self.claude_world = self.tmp / "claude_world.json"
        self.claude_world.write_text(json.dumps({"seq": 0, "behaviors": [], "calls": []}), encoding="utf-8")
        env = unittest.mock.patch.dict(os.environ, {"FAKE_CLAUDE_WORLD": str(self.claude_world)})
        env.start()
        self.addCleanup(env.stop)
        self.overload_seconds(2)
        for tid in ("01", "02"):
            self.on_claude(tid, "CREW")
        catalog = json.loads(CATALOG_MULTI.read_text(encoding="utf-8"))
        self.set_state(CLAUDE=str(wrapper), CATALOG=str(CATALOG_MULTI), ROLE_CREW=PAIR, CREW_TOP="max",
                       LAUNCH_STYLE_claude_opus_high="flag", LAUNCH_STYLE_claude_opus_max="flag",
                       PROBE_HARNESS_VERSIONS=probe.harness_versions(catalog), USAGE_RESET_MARGIN=0)
        self.final = []
        patcher = unittest.mock.patch.object(stations, "finish_advance", self.final_checks)
        patcher.start()
        self.addCleanup(patcher.stop)

    def final_checks(self, d, **kw):
        self.final.append(kw)
        raise driver.Stop("done")

    def overload_seconds(self, seconds):
        """How long after an overloaded service the run retries; the environment's value, which the adapter reads."""
        env = unittest.mock.patch.dict(os.environ, {"OVERLOAD_RETRY_SECONDS": str(seconds)})
        env.start()
        self.addCleanup(env.stop)

    def on_claude(self, tid, key):
        meta = self.docs / "tasks" / f"{tid}.meta"
        lines = [f"{key}={PAIR}" if line.startswith(f"{key}=") else line
                 for line in meta.read_text(encoding="utf-8").splitlines()]
        meta.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def one_task(self):
        (self.run_dir / "queue.txt").write_text("01\n", encoding="utf-8")

    def claude(self, *items):
        w = json.loads(self.claude_world.read_text(encoding="utf-8"))
        w["behaviors"] += [{"do": i} if isinstance(i, str) else i for i in items]
        self.claude_world.write_text(json.dumps(w), encoding="utf-8")

    def claude_calls(self):
        return json.loads(self.claude_world.read_text(encoding="utf-8"))["calls"]

    @staticmethod
    def limit_event(resets):
        """A rejected rate_limit_event with this reset time, then the limit the CLI reports."""
        event = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": resets}}
        return {"do": "response", "raw_stdout": json.dumps(event), "raw_stderr": "You've hit your limit", "rc": 1}

    def launches(self):
        """Record LIMIT_RETRY as it is when each worker is about to start."""
        seen = []
        real = driver.Driver.launch_decision

        def decision(d, label):
            seen.append(d.state().get("LIMIT_RETRY"))
            return real(d, label)

        patcher = unittest.mock.patch.object(driver.Driver, "launch_decision", decision)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def waits(self):
        return [s for s in self.says() if s.startswith("Usage limit on ")]


class Waiting(UsageBase):
    def test_known_reset_waits_and_retries_the_same_step_on_the_same_pair(self):
        for spaced in (False, True):
            with self.subTest(a_run_folder_with_a_space=spaced):
                if spaced:
                    self.doCleanups()
                    self.setUp()
                    self.move_to_a_spaced_folder()
                self.one_task()
                self.set_state(AFTER_LIMIT="continue")
                resets = int(time.time()) + 3
                self.claude(self.limit_event(resets), "commit")
                self.behave("pass", "pass")
                seen = self.launches()
                self.drive()
                self.assertGreaterEqual(time.time(), resets)
                self.assert_stopped("done")
                self.assertEqual(self.waits(), [SAID.format(pair=PAIR, at=hhmm(resets))], self.output)
                self.assertNotIn("PROMPT", self.kinds())
                for line in (f"[progress] usage limit on {PAIR}: waiting until {hhmm(resets)}, then retrying\n",
                             f"[progress] usage limit on {PAIR}: retrying\n"):
                    self.assertIn(line, self.progress())
                first, second = self.claude_calls()
                self.assertEqual((second["model"], second["effort"]), (first["model"], first["effort"]))
                self.assertEqual(seen[:2], [None, "launch"])
                self.assertEqual((self.merged(), self.st("ROLE_CREW"), self.st("USAGE_WAIT_UNTIL"),
                                  self.st("LIMIT_RETRY"), self.st("USAGE_AUTO_RETRIES")),
                                 (["01"], PAIR, None, None, "0"), self.output)

    def test_flight_director_limit_and_probe_limit_take_the_same_path(self):
        self.clear_styles(PAIR, "claude:opus@max")
        self.set_state(PHASE="design", STEP="1 probe", ROLE_DIRECTOR=PAIR, ROLE_SAFETY=PAIR, AFTER_LIMIT="continue")
        routed = []

        def result(d, saved):
            routed.append(Path(saved).read_text(encoding="utf-8").splitlines()[0])
            raise driver.Stop("done")

        patcher = unittest.mock.patch.object(stations, "director_result", result)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The test launch is limited, retried and passes (as does the Crew's top effort); then the Flight Director.
        self.claude(OVERLOADED, "ok", "ok", OVERLOADED,
                    {"do": "response", "text": "RESULT: COMMITTED\n", "session_id": "dir_1"})
        self.drive()
        self.assert_stopped("done")
        self.assertEqual(routed, ["RESULT: COMMITTED"], f"{self.items()}\n{self.output}")
        self.assertNotIn("PROMPT", self.kinds())
        self.assertEqual(len(self.waits()), 2, self.items())
        calls = [(c["model"], c["effort"]) for c in self.claude_calls()]
        self.assertEqual(calls, [("opus", "high"), ("opus", "high"), ("opus", "max"), ("opus", "high"),
                                 ("opus", "high")])
        self.assertEqual(self.claude_calls()[4]["prompt"], self.claude_calls()[3]["prompt"])  # the same job again
        self.assertEqual(self.progress().count(f"[progress] usage limit on {PAIR}: retrying\n"), 2)


class TheSwitch(UsageBase):
    """The four cells: the switch (AFTER_LIMIT) off or on, and a session listening or not when the limit resets. The
    Crew's round on task 01 is limited, with two tasks queued. In every cell that round is retried and finished."""

    def limited_crew(self, listener=True, **state):
        self.set_state(**state)
        self.claude(OVERLOADED, "commit", "commit")
        self.behave("pass", "pass", "pass", "pass")
        if not listener:
            real = driver.Driver.wait_out

            def wait_out(d):
                runbox.beat(d.run_dir, now=time.time() - 700)  # the session stopped listening during the wait
                real(d)

            patcher = unittest.mock.patch.object(driver.Driver, "wait_out", wait_out)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.drive()

    def assert_stopped_after_the_crew(self, reason):
        self.assert_stopped(reason)
        self.assertEqual((len(self.claude_calls()), self.calls()), (2, []), self.output)  # no reviewer started
        self.assertEqual(len(list((self.run_dir / "gates").glob("01-*.log"))), 1, self.output)  # the gate ran
        self.assertEqual((self.merged(), self.st("LIMIT_RETRY"), self.final), ([], None, []), self.output)
        self.assertNotIn("PROMPT", self.kinds())

    def test_switch_off_with_a_listener_stops_after_the_step(self):
        self.limited_crew()
        self.assert_stopped_after_the_crew("limit")

    def test_switch_off_without_a_listener_stops_after_the_step(self):
        self.limited_crew(listener=False)
        self.assert_stopped_after_the_crew("limit")

    def test_switch_on_with_a_listener_carries_on(self):
        self.limited_crew(AFTER_LIMIT="continue")
        self.assert_stopped("done")
        self.assertEqual((self.merged(), len(self.claude_calls()), len(self.calls()), len(self.final)),
                         (["01", "02"], 3, 4, 1), self.output)

    def test_switch_on_without_a_listener_stops_unattended(self):
        self.limited_crew(listener=False, AFTER_LIMIT="continue")
        self.assert_stopped_after_the_crew("unattended")

    def test_continuing_after_a_limit_stop_starts_the_next_worker(self):
        self.limited_crew(AFTER_LIMIT="stop")
        self.assert_stopped_after_the_crew("limit")
        runbox.beat(self.run_dir)
        self.drive()
        self.assert_stopped("done")
        self.assertIn("Check that every requirement", self.calls()[0]["prompt"])  # task 01's stage 1 reviewer
        self.assertEqual((self.merged(), len(self.claude_calls())), (["01", "02"], 3), self.output)  # 02's Crew only

    def test_a_question_drops_what_the_retry_left_for_the_next_worker(self):
        # LIMIT_RETRY is for the worker after the retry. When the run needs the user first, that stop comes first.
        for kind in runbox.AWAITING_KINDS:
            with self.subTest(kind):
                self.set_state(LIMIT_RETRY="stop")
                driver.Driver(self.state).emit(kind, "/r/question.md")
                self.assertIsNone(self.st("LIMIT_RETRY"))
        with self.subTest("a prompt the driver asks itself"):
            self.set_state(LIMIT_RETRY="stop")
            with self.assertRaises(driver.Stop):
                driver.Driver(self.state).ask("test", "A question.", ["yes"])
            self.assertIsNone(self.st("LIMIT_RETRY"))
        with self.subTest("a note asks nothing"):
            self.set_state(LIMIT_RETRY="stop")
            driver.Driver(self.state).say("A note.")
            self.assertEqual(self.st("LIMIT_RETRY"), "stop")


# A limit that names no reset time.
UNKNOWN_RESET = {"do": "response", "raw_stderr": "You've hit your limit", "rc": 1}


class Asking(UsageBase):
    def setUp(self):
        super().setUp()
        self.one_task()

    def asked(self, words, resets=None):
        """The last item is the driver's usage prompt with these words; with a reset time its file says when."""
        self.assert_stopped("needs-user")
        kind, (path, *got) = self.items()[-1]
        self.assertEqual((kind, got, self.st("DRIVER_PROMPT")), ("PROMPT", words, "usage"), self.output)
        text = Path(path).read_text(encoding="utf-8")
        first = f"A worker on task 01 hit its model's usage limit: {self.st('USAGE_DETAIL')}\n"
        self.assertTrue(text.startswith(first), text)
        if resets is None:
            self.assertNotIn("The limit resets at", text)
        else:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(resets))
            self.assertTrue(text.endswith(f"\nThe limit resets at {when}.\n"), text)

    def test_unknown_reset_asks_without_wait(self):
        self.claude(UNKNOWN_RESET)
        self.drive()
        self.asked(["retry", "switch", "pause", "stop"])
        self.assertEqual((self.waits(), self.st("USAGE_WAIT_UNTIL")), ([], None))
        self.assertTrue((self.run_dir / "results" / "usage-1.txt").is_file())

    def test_a_reset_time_the_state_cannot_name_is_unknown(self):
        for reset in ("soon", "12.5", "-3", "9" * 30, ""):
            with self.subTest(reset=reset):
                self.set_state(USAGE_RESET=reset, USAGE_STEP="01-impl-1", USAGE_AUTO_RETRIES=None)
                with self.assertRaises(driver.Stop):
                    stations.usage(driver.Driver(self.state), "A worker", "5-hour limit", retry="task")
                kind, (path, *words) = self.items()[-1]
                self.assertEqual((kind, words), ("PROMPT", ["retry", "switch", "pause", "stop"]))
                self.assertNotIn("The limit resets at", Path(path).read_text(encoding="utf-8"))

    def test_reset_beyond_the_maximum_asks_with_wait(self):
        self.set_state(USAGE_WAIT_MAX=1)
        resets = int(time.time()) + 6
        self.claude(self.limit_event(resets))
        self.drive()
        self.asked(["retry", "wait", "switch", "pause", "stop"], resets)
        self.assertEqual(self.waits(), [])
        self.answer("reply-word", "wait")
        self.claude("commit")
        self.drive()
        self.assertGreaterEqual(time.time(), resets)
        self.assert_stopped("limit")
        self.assertEqual((len(self.claude_calls()), self.st("USAGE_AUTO_RETRIES"), self.st("USAGE_WAIT_UNTIL")),
                         (2, "1", None), self.output)
        self.assertIn(f"[progress] usage limit on {PAIR}: retrying\n", self.progress())

    def test_third_retry_in_a_row_asks(self):
        # A reviewer's label changes each time its review is started again; the Crew's stays.
        for who in ("the Crew", "a reviewer"):
            with self.subTest(who):
                if who == "a reviewer":
                    self.doCleanups()
                    self.setUp()
                    self.on_claude("01", "REVIEW_1")
                    self.claude("commit")
                before = ["commit"] if who == "a reviewer" else []
                self.overload_seconds(1)
                self.set_state(AFTER_LIMIT="continue")
                self.claude(*[OVERLOADED] * 4)
                self.drive()
                kind, (_, *words) = self.items()[-1]
                self.assertEqual((kind, words), ("PROMPT", ["retry", "wait", "switch", "pause", "stop"]), self.output)
                self.assertEqual((len(self.waits()), len(self.claude_calls())), (3, len(before) + 4), self.output)
                self.assertEqual(self.st("USAGE_AUTO_RETRIES"), "3")
                # retry there starts the count over: the next limit is waited out again, not asked about.
                self.answer("reply-word", "retry")
                self.claude(OVERLOADED, *(["pass"] if who == "a reviewer" else ["commit"]))
                self.behave(*(["pass"] if who == "a reviewer" else ["pass", "pass"]))
                self.drive()
                self.assert_stopped("done")
                self.assertEqual((len(self.waits()), self.kinds().count("PROMPT"), self.merged()), (4, 1, ["01"]),
                                 self.output)

    def test_a_reset_that_has_passed_since_the_limit_is_retried_at_once(self):
        # A loop shows its usage prompt again after a pause there, maybe long after the reset.
        self.claude(UNKNOWN_RESET)
        self.drive()
        self.answer("reply-word", "pause")
        self.drive()
        self.assert_stopped("paused")
        self.set_state(USAGE_RESET=int(time.time()) - 3600, AFTER_LIMIT="continue")
        self.claude("commit")
        self.behave("pass", "pass")
        began = time.monotonic()
        self.drive()  # the loop shows its prompt again
        self.assert_stopped("done")
        self.assertLess(time.monotonic() - began, 30)
        self.assertEqual(self.merged(), ["01"], self.output)

    def test_another_step_resets_the_count(self):
        self.set_state(USAGE_AUTO_RETRIES=3, USAGE_LAST_STEP="02-implement", AFTER_LIMIT="continue")
        self.claude(OVERLOADED, "commit")
        self.behave("pass", "pass")
        self.drive()
        self.assert_stopped("done")
        self.assertEqual((len(self.waits()), self.merged(), self.st("USAGE_LAST_STEP")), (1, ["01"], "01-implement"),
                         self.output)
        self.assertNotIn("PROMPT", self.kinds())

    def test_only_a_completed_step_resets_the_count(self):
        d = driver.Driver(self.state)
        for limited, count in ((True, "2"), (False, "0")):
            with self.subTest(limited=limited):
                self.set_state(USAGE_AUTO_RETRIES=2)
                d.settled(limited)
                self.assertEqual(self.st("USAGE_AUTO_RETRIES"), count)
        for line, count in ((f"USAGE_LIMIT {PAIR} limit", "2"), ("ERROR broke", "2")):
            with self.subTest(line=line):
                self.set_state(USAGE_AUTO_RETRIES=2)
                with unittest.mock.patch.object(stations, "usage"), \
                        unittest.mock.patch.dict(stations.ROUTES, {("design", "ERROR"): lambda d, line: None}):
                    stations.route(d, "design", 31, line)
                self.assertEqual(self.st("USAGE_AUTO_RETRIES"), count)

    def test_overloaded_is_retried_after_the_overload_setting(self):
        self.overload_seconds(1)
        self.set_state(USAGE_RESET_MARGIN=2)
        self.claude(OVERLOADED, "commit")
        began = time.time()
        self.drive()
        self.assertGreaterEqual(time.time(), int(began + 1) + 2)  # the reset time and the margin after it
        self.assert_stopped("limit")
        self.assertEqual(len(self.claude_calls()), 2, self.output)
        self.assertNotIn("PROMPT", self.kinds())


class StoppedWaits(UsageBase):
    def setUp(self):
        super().setUp()
        self.one_task()

    def waiting_driver(self, seconds):
        """A driver in a process of its own, once its wait for the Crew's limit is on: (it, when the wait ends)."""
        self.overload_seconds(seconds)
        self.claude(OVERLOADED)
        proc = self.drive_process()
        self.wait_until(lambda: self.waits() and self.st("USAGE_WAIT_UNTIL"), "the driver to wait")
        return proc, int(self.st("USAGE_WAIT_UNTIL"))

    def end(self, proc, sig):
        proc.send_signal(sig)
        proc.wait(timeout=20)

    def test_driver_restarted_during_a_wait_resumes_it(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):  # paused, or killed without a word
            with self.subTest(sig.name):
                if sig == signal.SIGKILL:
                    self.doCleanups()
                    self.setUp()
                proc, until = self.waiting_driver(5)
                self.end(proc, sig)
                self.assertEqual((self.st("USAGE_WAIT_UNTIL"), len(self.claude_calls())), (str(until), 1))
                self.claude("commit")
                self.drive()
                self.assertGreaterEqual(time.time(), until)
                self.assert_stopped("limit")
                self.assertEqual((len(self.claude_calls()), len(self.waits()), self.st("USAGE_WAIT_UNTIL")),
                                 (2, 1, None), self.output)
                self.assertNotIn("PROMPT", self.kinds())

    def test_driver_restarted_after_the_deadline_retries_at_once(self):
        proc, until = self.waiting_driver(3)
        self.end(proc, signal.SIGTERM)
        time.sleep(max(0.0, until - time.time()) + 0.1)
        self.claude("commit")
        sleeps = unittest.mock.patch.object(driver.time, "sleep", side_effect=AssertionError("the driver slept"))
        with sleeps as slept:
            real = driver.Driver.launch_decision

            def launch_decision(d, label):
                slept.side_effect = None  # a worker's own run may sleep
                return real(d, label)

            with unittest.mock.patch.object(driver.Driver, "launch_decision", launch_decision):
                self.drive()
        self.assert_stopped("limit")
        self.assertEqual((len(self.claude_calls()), len(self.waits())), (2, 1), self.output)

    def test_pause_ends_a_wait_within_two_seconds(self):
        self.overload_seconds(60)
        self.claude(OVERLOADED)
        self.autopilot("start")
        self.wait_until(lambda: self.waits() and self.st("USAGE_WAIT_UNTIL"), "the driver to wait")
        until = self.st("USAGE_WAIT_UNTIL")
        began = time.monotonic()
        rc, last, lines = self.autopilot("pause")
        self.assertLess(time.monotonic() - began, 2, lines)
        self.assertEqual((rc, last.split()[0]), (0, "STOPPED"), lines)
        self.wait_until(lambda: self.stopped() == ("stopped", "paused"), "the driver to record its stop")
        self.assertEqual((self.st("USAGE_WAIT_UNTIL"), len(self.claude_calls())), (until, 1))

    def request_during_the_wait(self, kind):
        """Write this request once the driver in this process has begun to wait."""
        real = driver.Driver.wait_out

        def wait_out(d):
            if not any(item["kind"] == kind for item in self.inbox()):
                runbox.request(self.run_dir, kind, session="test")
            real(d)

        patcher = unittest.mock.patch.object(driver.Driver, "wait_out", wait_out)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stop_item_ends_a_wait(self):
        report = self.stop_at_the_report()
        self.overload_seconds(60)
        self.claude(OVERLOADED)
        self.request_during_the_wait("stop")
        began = time.monotonic()
        self.drive()
        self.assertLess(time.monotonic() - began, 30)
        self.assert_stopped("done")
        self.assertEqual((len(report), len(self.claude_calls()), self.kinds()), (1, 1, ["SAY"]), self.output)
        # The wait is over for good: no later wait or driver is to take it up again.
        self.assertEqual((self.st("USAGE_WAIT_UNTIL"), self.st("LIMIT_RETRY")), (None, None))

    def test_a_stop_after_a_pause_in_a_wait_reaches_the_report(self):
        # autopilot.py stop: a stop item, then pause, then a new driver.
        self.set_state(USAGE_WAIT_UNTIL=int(time.time()) + 60, USAGE_RETRY_CALL="task", LIMIT_RETRY="stop")
        runbox.request(self.run_dir, "stop", session="test")
        report = self.stop_at_the_report()
        self.drive()
        self.assert_stopped("done")
        self.assertEqual((len(report), self.st("USAGE_WAIT_UNTIL"), self.st("LIMIT_RETRY")), (1, None, None))

    def test_a_stop_during_the_wait_of_a_starting_drivers_test_launch_hands_no_answer_on(self):
        report = self.stop_at_the_report()
        self.clear_styles(PAIR)
        self.overload_seconds(60)
        self.claude(OVERLOADED)
        runbox.emit(self.run_dir, "PROMPT", "/r/prompt-1.md", "yes", "no")
        self.answer("reply-word", "yes")  # a loop's prompt: handed on, it would go to the task loop
        runbox.request(self.run_dir, "attach", session="test")
        self.set_state(PROBE_HARNESS_VERSIONS="older")
        self.request_during_the_wait("stop")
        self.drive()
        self.assert_stopped("done")
        self.assertEqual((len(report), len(self.claude_calls()), self.st("DELIVERED_ANSWER")), (1, 1, None),
                         f"{self.items()}\n{self.output}")

    def report_on_claude(self):
        """A stop was asked for, and the closing report's Flight Director runs on the Claude fake."""
        self.set_state(STEP="5 7", STOP_REQUESTED="yes", GROUND_CREW_PAIR=PAIR)
        return self.report_reply()

    def test_a_limit_met_by_the_report_a_stop_asked_for_is_waited_out(self):
        reply, report = self.report_on_claude()
        self.overload_seconds(3)
        self.claude(OVERLOADED, reply)
        began = time.time()
        self.drive()
        self.assert_stopped("done")
        self.assertGreaterEqual(time.time(), int(began) + 3)
        self.assertEqual((len(self.claude_calls()), len(self.waits()), self.items()[-1]),
                         (2, 1, ("DONE", [report])), self.output)

    def test_a_driver_restarted_during_the_reports_wait_waits_before_it_calls_again(self):
        reply, report = self.report_on_claude()
        proc, until = self.waiting_driver(5)
        self.end(proc, signal.SIGTERM)
        self.claude(reply)
        self.drive()
        self.assertGreaterEqual(time.time(), until)
        self.assert_stopped("done")
        self.assertEqual((len(self.claude_calls()), len(self.waits()), self.items()[-1]),
                         (2, 1, ("DONE", [report])), self.output)

    def test_a_half_written_request_during_a_wait_stops_the_driver_and_the_wait_stays(self):
        self.overload_seconds(60)
        self.claude(OVERLOADED)
        real = driver.Driver.wait_out

        def wait_out(d):
            (self.run_dir / "inbox").mkdir(exist_ok=True)
            (self.run_dir / "inbox" / "0001.json").write_text('{"v": 1, "ki', encoding="utf-8")
            real(d)

        with unittest.mock.patch.object(driver.Driver, "wait_out", wait_out), \
                unittest.mock.patch.object(runbox, "READ_GRACE", 0.2):
            self.drive()
        self.assert_stopped("error")
        self.assertEqual(self.items()[-1], ("ERROR", [f"BAD_RECORD {self.run_dir / 'inbox' / '0001.json'}"]))
        self.assertTrue(self.st("USAGE_WAIT_UNTIL"))


if __name__ == "__main__":
    unittest.main()
