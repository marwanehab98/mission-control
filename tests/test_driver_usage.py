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
        self.stand_in_for_the_final_checks()

    def stand_in_for_the_final_checks(self):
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

    def one_pair(self):
        """Every pick and reviewer on PAIR, with the Crew's top effort the same pair: the resume set is that one pair,
        so a single test launch pays what a run owes."""
        for tid in ("01", "02"):
            self.on_claude(tid, "REVIEW_1")
            self.on_claude(tid, "REVIEW_2")
        self.set_state(ROLE_DIRECTOR=PAIR, ROLE_SAFETY=PAIR, CREW_TOP="high", GROUND_CREW_PAIR=PAIR)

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

    def stop_at_route(self, source, word):
        """The driver stops as done at this status."""

        def stop(d, line):
            raise driver.Stop("done")

        patcher = unittest.mock.patch.dict(stations.ROUTES, {(source, word): stop})
        patcher.start()
        self.addCleanup(patcher.stop)

    def retries(self):
        """The retries the driver made by itself, each of which ends a wait, said or not."""
        return self.progress().count(f"[progress] usage limit on {PAIR}: retrying\n")

    def paused_as_it_waits(self):
        """Run the driver until it begins to wait for a limit, and pause it there."""

        def wait_out(d):
            raise driver.Stop("paused")

        with unittest.mock.patch.object(driver.Driver, "wait_out", wait_out):
            self.drive()
        self.assert_stopped("paused")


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
            self.assertTrue(text.endswith(f'\nThe limit resets at {when}. Reply "wait" to wait until then and '
                                          'retry.\n'), text)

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
                self.assertEqual((self.retries(), len(self.claude_calls())), (3, len(before) + 4), self.output)
                self.assertEqual(self.st("USAGE_AUTO_RETRIES"), "3")
                # retry there starts the count over: the next limit is waited out again, not asked about.
                self.answer("reply-word", "retry")
                self.claude(OVERLOADED, *(["pass"] if who == "a reviewer" else ["commit"]))
                self.behave(*(["pass"] if who == "a reviewer" else ["pass", "pass"]))
                self.drive()
                self.assert_stopped("done")
                self.assertEqual((self.retries(), self.kinds().count("PROMPT"), self.merged()), (4, 1, ["01"]),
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
        # Nothing waits, so nothing says it does: only the retry is logged.
        self.assertEqual((self.waits(), self.progress().count("waiting until"), self.retries()), ([], 0, 1),
                         self.output)

    def test_a_wait_is_said_only_while_there_is_time_left_of_it(self):
        now = int(time.time())
        for name, reset, margin, said in (("the reset is past, the margin after it is not", now - 5, 60, True),
                                          ("the margin has passed too", now - 120, 60, False),
                                          ("the wait ends this second", now, 0, False)):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self.set_state(USAGE_RESET=reset, USAGE_STEP="01-implement", USAGE_PAIR=PAIR,
                               USAGE_RESET_MARGIN=margin)

                def wait_out(d):
                    raise driver.Stop("paused")

                with unittest.mock.patch.object(driver.Driver, "wait_out", wait_out), self.assertRaises(driver.Stop):
                    stations.usage(driver.Driver(self.state, clock=lambda: now), "A worker", "a limit", retry="task")
                lines = [line for line in self.progress().splitlines() if "waiting until" in line]
                self.assertEqual((self.st("USAGE_WAIT_UNTIL"), len(self.waits()), len(lines)),
                                 (str(reset + margin), int(said), int(said)))

    def test_every_message_about_a_wait_names_the_time_it_ends(self):
        # The reset time plus USAGE_RESET_MARGIN, which here falls in the next minute.
        resets = (int(time.time()) // 60 + 3) * 60 + 45
        until = resets + 30
        self.assertNotEqual(hhmm(until), hhmm(resets))
        self.set_state(USAGE_RESET_MARGIN=30)
        self.claude(self.limit_event(resets))
        self.paused_as_it_waits()
        self.assertEqual(self.st("USAGE_WAIT_UNTIL"), str(until))
        self.assertEqual(self.waits(), [SAID.format(pair=PAIR, at=hhmm(until))], self.output)
        self.assertIn(f"[progress] usage limit on {PAIR}: waiting until {hhmm(until)}, then retrying\n",
                      self.progress())
        rc, last, lines = self.autopilot("status")
        self.assertIn(f"USAGE_WAIT_UNTIL {time.strftime('%Y-%m-%d %H:%M', time.localtime(until))}", lines)

    def test_a_wait_is_recorded_before_anything_says_it(self):
        # So that a driver killed between the two resumes the wait and does not say it a second time.
        self.overload_seconds(30)  # nothing waits that long: the driver is paused as the wait begins
        self.claude(OVERLOADED)
        seen, real_say, real_log = [], driver.Driver.say, common.Run.log

        def say(d, text):
            seen.append(("said", self.st("USAGE_WAIT_UNTIL"), self.st("USAGE_RETRY_CALL")))
            real_say(d, text)

        def log(run, text):
            if "waiting until" in text:
                seen.append(("logged", self.st("USAGE_WAIT_UNTIL"), self.st("USAGE_RETRY_CALL")))
            real_log(run, text)

        with unittest.mock.patch.object(driver.Driver, "say", say), unittest.mock.patch.object(common.Run, "log", log):
            self.paused_as_it_waits()
        until = self.st("USAGE_WAIT_UNTIL")
        self.assertTrue(until)
        self.assertEqual(seen, [("said", until, "task"), ("logged", until, "task")], self.output)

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


class BeforeAWorker(UsageBase):
    """Driver.launch_decision, row by row and in its order: a stop, the retry after a limit (LIMIT_RETRY "launch"),
    the stop that follows it ("stop"), nobody listening, the test launch the run owes, else the worker starts. While
    the report is written for a stop, the stop row, the limit's stop and the owed launch do not hold it back."""

    OWED = {"RESUME_PROBE_OWED": "yes"}  # the run owes a test launch, which row 5 holds a worker back for
    # (name, what is going on: None, "stop" (asked for), "reporting" (a stop's report is written), "probing" (a test
    #  launch of the driver's own) or "retrying" (the user replied "retry" at the usage question), LIMIT_RETRY,
    #  AFTER_LIMIT, a session listens, more state, why the worker does not start (None: it starts), LIMIT_RETRY
    #  afterwards)
    ROWS = [
        ("1 before 3", "stop", "stop", None, True, {}, "stop", "stop"),
        ("1 before 4", "stop", None, None, False, {}, "stop", None),
        ("1 before 5", "stop", None, None, True, OWED, "stop", None),
        ("2, switch unset, nobody listens", None, "launch", None, False, {}, None, "stop"),
        ("2, switch off", None, "launch", "stop", True, {}, None, "stop"),
        ("2, switch on, nobody listens", None, "launch", "continue", False, {}, None, None),
        ("3, with a listener", None, "stop", "continue", True, {}, "limit", None),
        ("3 before 4", None, "stop", None, False, {}, "limit", None),
        ("3 before 5", None, "stop", None, True, OWED, "limit", None),
        ("4", None, None, "continue", False, {}, "unattended", None),
        ("4 before 5", None, None, "continue", False, OWED, "unattended", None),
        ("5", None, None, None, True, OWED, "probe-owed", None),
        ("5 skipped while LIMIT_RETRY=launch", None, "launch", "continue", True, OWED, None, None),
        ("5 skipped while a limit's wait is on", None, None, None, True, {**OWED, "USAGE_WAIT_UNTIL": "1"}, None, None),
        ("5 skipped while the usage question is open", None, None, None, True, {**OWED, "DRIVER_PROMPT": "usage"},
         None, None),
        ("5 skipped while a Flight Director call is to be asked about again", None, None, None, True,
         {**OWED, "OPEN_USAGE_PROMPT": "yes"}, None, None),
        ("5 skipped for the retry the user asked for", "retrying", None, None, True, OWED, None, None),
        ("5 skipped for the driver's own test launch", "probing", None, None, True, OWED, None, None),
        ("5 skipped while reporting", "reporting", None, None, True, OWED, None, None),
        ("6", None, None, None, True, {}, None, None),
        ("report: its own worker", "reporting", None, None, True, {}, None, None),
        ("report: 4 holds", "reporting", None, None, False, {}, "unattended", None),
        ("report: the retry of its limit", "reporting", "launch", None, False, {}, None, None),
        ("report: no limit stop after a retry", "reporting", "launch", "stop", True, {}, None, None),
        ("report: a limit stop left over", "reporting", "stop", None, True, {}, None, None),
        ("report: left over, nobody listens", "reporting", "stop", None, False, {}, "unattended", None),
    ]

    def test_the_decision_table(self):
        for name, going_on, retry, after, listens, more, why, left in self.ROWS:
            with self.subTest(name):
                self.set_state(**dict.fromkeys(("RESUME_PROBE_OWED", "USAGE_WAIT_UNTIL", "DRIVER_PROMPT",
                                                "OPEN_USAGE_PROMPT")))
                self.set_state(STOP_REQUESTED="yes" if going_on in ("stop", "reporting") else None, LIMIT_RETRY=retry,
                               AFTER_LIMIT=after, **more)
                runbox.beat(self.run_dir, now=time.time() - (0 if listens else 700))
                d = driver.Driver(self.state)
                d.reporting, d.probing = going_on == "reporting", going_on == "probing"
                d.retry_asked = going_on == "retrying"
                # What a call that must not be held back asks before it is made (stations._owed_launch_first).
                self.assertEqual(d.holds_for_probe(), why == "probe-owed")
                try:
                    d.launch_decision("w")
                    got = None
                except common.Halt as halt:
                    got = halt.reason
                self.assertEqual((got, self.st("LIMIT_RETRY")), (why, left))
                # Only the launch itself, once it passes, pays what is owed.
                self.assertEqual(self.st("RESUME_PROBE_OWED"), more.get("RESUME_PROBE_OWED"))


class AStopTheRunAsksFor(UsageBase):
    """With the switch off, the report that a stop leads to is not cut off by the limit's own stop."""

    def assert_reported(self, report):
        self.assert_stopped("done")
        self.assertEqual((self.items()[-1], self.st("LIMIT_RETRY")), (("DONE", [report]), None), self.output)

    def test_the_retried_job_that_asks_to_stop_is_followed_by_the_report(self):
        self.commit_plan(VERIFY_1="false")  # the failing baseline sends the Flight Director a job during the set-up
        self.set_state(STEP="3 setup", ROLE_DIRECTOR=PAIR,
                       FLIGHT_MANIFEST=str(self.docs_wt / "plan" / "flight-manifest.txt"))
        reply, report = self.report_reply()
        self.claude(OVERLOADED, {"do": "response", "text": "RESULT: STOP\n"})
        self.behave(reply)  # the report runs on the plan's GROUND_CREW_PAIR or the Director's pick
        self.claude(reply)
        self.drive()
        self.assert_reported(report)
        self.assertEqual(len(self.waits()), 1, self.items())

    def test_a_loops_stop_after_a_retry_is_followed_by_the_report(self):
        reply, report = self.report_reply()
        self.set_state(LIMIT_RETRY="stop")
        self.behave(reply)
        stations.route(driver.Driver(self.state), "task", common.STOP, "STOP user stopped the run")
        self.assertEqual(self.st("STOP_REQUESTED"), "yes")
        self.drive()
        self.assert_reported(report)

    def test_a_reports_retried_call_that_needs_another_worker_gets_it(self):
        note = self.relay / "001-notice.md"
        note.write_text("A notice.\n", encoding="utf-8")
        for name, first in (("a notice", f"RESULT: NOTIFY {note}"), ("a result nothing takes", "RESULT: BOGUS")):
            with self.subTest(name):
                if name != "a notice":
                    self.doCleanups()
                    self.setUp()
                self.set_state(STEP="5 7", STOP_REQUESTED="yes", GROUND_CREW_PAIR=PAIR)
                reply, report = self.report_reply()
                self.overload_seconds(2)
                self.claude(OVERLOADED, {"do": "response", "text": f"{first}\n", "session_id": "report_1"},
                            {**reply, "session_id": "report_1"})
                self.drive()
                self.assert_reported(report)
                self.assertEqual(len(self.claude_calls()), 3, self.output)


class AttachedDuringALimit(UsageBase):
    """A session that attaches while a limit is still to be dealt with, after the harnesses changed: no test launch
    comes before the interrupted call, or takes its place as the call to retry."""

    def setUp(self):
        super().setUp()
        self.one_task()

    def attach_after_an_update(self):
        runbox.request(self.run_dir, "attach", session="another")
        self.set_state(PROBE_HARNESS_VERSIONS="older")

    def paused_during_the_wait(self):
        self.overload_seconds(4)
        self.claude(OVERLOADED)
        proc = self.drive_process()
        self.wait_until(lambda: self.waits() and self.st("USAGE_WAIT_UNTIL"), "the driver to wait")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
        self.assert_stopped("paused")

    def test_the_wait_is_finished_and_the_interrupted_round_retried_first(self):
        self.paused_during_the_wait()
        self.attach_after_an_update()
        self.claude("commit")
        self.drive()
        self.assert_stopped("limit")
        first, second = self.claude_calls()
        # The limit left no conversation to resume: a new worker gets the round's spec and the hand-over note.
        self.assertTrue(second["prompt"].startswith(first["prompt"].rstrip("\n")), second["prompt"])
        self.assertIn("The previous worker on this round stopped because a usage limit.", second["prompt"])
        self.assertEqual((second["resume"], self.calls()), ("", []), self.output)
        self.assertEqual((self.st("USAGE_RETRY_CALL"), len(self.waits())), ("task", 1), self.output)
        self.assertEqual(len(list((self.run_dir / "gates").glob("01-*.log"))), 1, self.output)

    def test_a_users_reply_to_the_flight_director_is_what_is_sent_again(self):
        routed = []

        def result(d, saved):
            routed.append(Path(saved).read_text(encoding="utf-8").splitlines()[0])
            raise driver.Stop("done")

        patcher = unittest.mock.patch.object(stations, "director_result", result)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_state(PHASE="design", STEP="2 design", ROLE_DIRECTOR=PAIR, DIRECTOR_CONVERSATION_ID="dir_1",
                       DIRECTOR_KEEP_OPEN="yes", LAST_JOB="start")
        reply = self.relay / "001-from-user.md"
        reply.write_text("Approach A\n", encoding="utf-8")
        runbox.emit(self.run_dir, "RELAY", str(self.relay / "001-to-user.md"))
        self.answer("reply-file", str(reply))
        self.paused_during_the_wait()
        self.attach_after_an_update()
        self.claude({"do": "response", "text": "RESULT: COMMITTED\n", "session_id": "dir_1"})
        self.drive()
        self.assert_stopped("done")
        first, second = self.claude_calls()
        self.assertEqual((second["prompt"], second["resume"]), (first["prompt"], "dir_1"), self.output)
        self.assertEqual((routed, self.calls()), (["RESULT: COMMITTED"], []), self.output)

    def test_a_retry_due_when_its_driver_was_killed_is_the_first_worker(self):
        self.set_state(LIMIT_RETRY="launch", USAGE_RETRY_CALL="task")
        self.attach_after_an_update()
        self.claude("commit")
        self.drive()
        self.assert_stopped("limit")
        self.assertEqual((len(self.claude_calls()), self.calls()), (1, []), self.output)
        self.assertNotIn("This is a launch test.", self.claude_calls()[0]["prompt"])

    def test_an_open_usage_question_keeps_the_call_it_is_about(self):
        for name, state in (("unanswered", {}), ("a Flight Director call left to ask about again",
                                                 {"OPEN_USAGE_PROMPT": "yes", "DRIVER_PROMPT": None})):
            with self.subTest(name):
                if state:
                    self.doCleanups()
                    self.setUp()
                self.set_state(USAGE_RETRY_CALL="director", LAST_DIRECTOR_OP="notify-ack")
                if not state:
                    with self.assertRaises(driver.Stop):
                        driver.Driver(self.state).ask("usage", "A limit.", ["retry", "stop"])
                self.set_state(**state)
                self.attach_after_an_update()
                self.drive()
                self.assert_stopped("needs-user")
                self.assertEqual((self.claude_calls(), self.calls()), ([], []), self.output)
                self.assertEqual(self.st("USAGE_RETRY_CALL"), "director")

    def test_with_no_limit_pending_the_attach_still_test_launches(self):
        report = self.stop_at_the_report()
        self.attach_after_an_update()
        self.claude(UNKNOWN_RESET)
        self.behave("ok", "ok", "ok", "ok")
        self.drive()
        self.assertEqual((report, self.st("USAGE_RETRY_CALL")), ([], "probe resume"), self.output)
        self.assertIn("This is a launch test.", (self.claude_calls() or self.calls())[0]["prompt"])


class AfterTheRetry(UsageBase):
    """A session continued the run while a limit's wait was on, after the harnesses changed, and the run carries on
    with someone listening: the test launch it owes, put off behind the retry, comes before the next worker after the
    retry, not once the whole loop call has returned."""

    paused_during_the_wait = AttachedDuringALimit.paused_during_the_wait
    attach_after_an_update = AttachedDuringALimit.attach_after_an_update
    request_during_the_wait = StoppedWaits.request_during_the_wait
    after_the_worker = test_driver_run.Messages.after_the_worker
    drive_bounded = test_driver_run.Messages.drive_bounded

    def setUp(self):
        super().setUp()
        self.one_pair()
        self.set_state(AFTER_LIMIT="continue")

    def started(self):
        """The label of each worker that was let start, in order."""
        labels, real = [], driver.Driver.launch_decision

        def launch_decision(d, label):
            real(d, label)
            labels.append(label)

        patcher = unittest.mock.patch.object(driver.Driver, "launch_decision", launch_decision)
        patcher.start()
        self.addCleanup(patcher.stop)
        return labels

    def assert_the_launch_comes_next(self, started, retry, following):
        """The retry, then the one test launch the run owed, then the next worker."""
        probe_label = "probe-claude_opus_high-0"
        self.assertEqual(started[:3], [retry, probe_label, following], f"{started}\n{self.output}")
        self.assertEqual([label for label in started if label.startswith("probe-")], [probe_label], started)
        self.assertIsNone(self.st("RESUME_PROBE_OWED"), self.output)

    def test_it_comes_before_the_next_worker_after_the_retried_round(self):
        self.paused_during_the_wait()
        self.attach_after_an_update()
        self.claude("commit", "ok", "pass", "pass", "commit", "pass", "pass")
        started = self.started()
        self.drive_bounded()  # the driver that reads the attach waits out the rest, retries and makes the launch itself
        self.assert_stopped("done")
        self.assert_the_launch_comes_next(started, "01-implement", "01-s1-2")  # 01-s1-1 was held back
        self.assertEqual((self.merged(), len(self.final)), (["01", "02"], 1), self.output)

    def test_a_waiting_message_still_waits_for_the_task_in_progress(self):
        # The loop held back for the launch runs again before anything else, so a message sent during the wait is not
        # put into task 01 between its rounds: it goes to the Flight Director before task 02 starts.
        self.paused_during_the_wait()
        self.attach_after_an_update()
        message = self.relay / "001-from-user.md"
        message.write_text("Also cover the empty case.\n", encoding="utf-8")
        runbox.request(self.run_dir, "message", [str(message)], session="test")
        noted = {"do": "response", "text": "RESULT: NOTED\n"}
        self.claude("commit", "ok", "pass", "pass", noted, "commit", "pass", "pass")
        started = self.started()
        self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual(started[:6], ["01-implement", "probe-claude_opus_high-0", "01-s1-2", "01-s2-1",
                                       "director-user-message-1", "02-implement"], self.output)
        self.assertEqual((self.merged(), self.st("PENDING_MESSAGES")), (["01", "02"], ""), self.output)

    def asked_at_a_limit_then_continued(self):
        """The driver asks at a limit with no reset time, which holds the owed launch back too; then another session
        continues the run after the harnesses changed and replies "retry"."""
        self.claude(UNKNOWN_RESET)
        self.drive()
        self.assert_stopped("needs-user")
        self.attach_after_an_update()
        self.answer("reply-word", "retry")

    def test_a_retry_the_user_asks_for_comes_before_it(self):
        self.one_task()
        self.asked_at_a_limit_then_continued()
        self.claude("commit", "ok", "pass", "pass")
        started = self.started()
        self.drive_bounded()
        self.assert_stopped("done")
        self.assert_the_launch_comes_next(started, "01-implement", "01-s1-2")
        self.assertEqual(self.merged(), ["01"], self.output)

    def test_a_reply_to_the_flight_director_the_user_retries_is_sent_before_it(self):
        # Held back, the user's answer would be lost: nothing sends it again.
        self.set_state(PHASE="design", STEP="2 design", DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes",
                       LAST_JOB="start")
        reply, following = self.relay / "001-from-user.md", self.relay / "002-to-user.md"
        reply.write_text("Approach A\n", encoding="utf-8")
        following.write_text("The next question?\n", encoding="utf-8")
        runbox.emit(self.run_dir, "RELAY", str(self.relay / "001-to-user.md"))
        self.answer("reply-file", str(reply))
        self.asked_at_a_limit_then_continued()
        self.claude({"do": "response", "text": f"RESULT: RELAY {following}\n", "session_id": "dir_1"})
        started = self.started()
        self.drive_bounded()
        self.assert_stopped("needs-user")
        first, retried = self.claude_calls()
        self.assertEqual((retried["prompt"], retried["resume"]), (first["prompt"], "dir_1"), self.output)
        self.assertEqual((started, self.items()[-1], self.st("RESUME_PROBE_OWED")),
                         (["director-reply"], ("RELAY", [str(following)]), "yes"), self.output)

    def test_a_stop_while_it_is_owed_goes_to_the_report(self):
        for when in ("during the wait", "while the retried round runs"):
            with self.subTest(when):
                if when != "during the wait":
                    self.doCleanups()
                    self.setUp()
                self.paused_during_the_wait()
                self.attach_after_an_update()
                reply, report = self.report_reply()
                if when == "during the wait":
                    self.request_during_the_wait("stop")
                    self.claude(reply)
                else:
                    self.after_the_worker("01-implement", ("stop",))
                    self.claude("commit", reply)
                started = self.started()
                self.drive_bounded()  # a worker held back for ever would send the driver round and round
                self.assert_stopped("done")
                self.assertEqual((self.items()[-1], self.st("RESUME_PROBE_OWED")), (("DONE", [report]), "yes"),
                                 self.output)
                self.assertEqual([label for label in started if label.startswith("probe-")], [], started)


class HandedOverBase(UsageBase):
    """A worker asks, the Flight Director's consult meets a limit, and another session continues the run while it
    waits."""

    attach_after_an_update = AttachedDuringALimit.attach_after_an_update
    started = AfterTheRetry.started
    assert_the_launch_comes_next = AfterTheRetry.assert_the_launch_comes_next
    drive_bounded = test_driver_run.Messages.drive_bounded

    def setUp(self):
        super().setUp()
        self.one_pair()
        self.one_task()
        self.set_state(AFTER_LIMIT="continue")
        self.answer_file = self.relay / "answer.md"
        self.answer_file.write_text("Use the strict reading.\n", encoding="utf-8")
        self.answered = {"do": "response", "text": f"RESULT: ANSWER {self.answer_file}\n"}

    def continued_while_the_consult_waits(self, *behaviors):
        """The worker the script names asks, the Flight Director's consult is limited, and while the run waits, another
        session continues it after the harnesses changed. Then the driver runs on these behaviors."""
        self.claude("ask", OVERLOADED)
        self.paused_as_it_waits()
        self.attach_after_an_update()
        self.claude(*behaviors)
        return self.started()

    def assert_the_answer_arrived(self, call):
        """call resumed the asking worker's conversation, sess_1, with the Flight Director's answer."""
        self.assertEqual(call["resume"], "sess_1", f"{call}\n{self.output}")
        self.assertIn("Use the strict reading.", call["prompt"], self.output)


class AnswersAndNotices(HandedOverBase):
    """Calls that would lose or repeat what they carry if their worker were held back for the owed test launch: the
    answer to a worker's question, which a loop takes before it launches the worker, the acknowledgement of a Flight
    Director's notice, and a Flight Director job of the set-up. The launch comes before such a call, after the retry as
    everywhere."""

    def test_a_consult_answer_reaches_the_crew_that_asked(self):
        started = self.continued_while_the_consult_waits(self.answered, "ok", "commit", "pass", "pass")
        self.drive_bounded()
        self.assert_stopped("done")
        self.assert_the_launch_comes_next(started, "director-consult-1", "01-implement")
        self.assert_the_answer_arrived(self.claude_calls()[4])
        self.assertEqual(self.merged(), ["01"], self.output)

    def test_a_consult_answer_reaches_the_design_worker_that_asked(self):
        concepts = self.tmp / "concepts.md"
        concepts.write_text("concepts\n", encoding="utf-8")
        self.set_state(PHASE="design", STEP="run_design start", DESIGN_PHASE="start", DESIGN_NEED=f"lens\t{concepts}",
                       DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes", LAST_JOB="start")
        self.stop_at_route("design", "DIRECTOR_JOB")
        lens = {"do": "response", "text": "done\n", "edit": str(self.run_dir / "lens-1.md"), "edit_text": "Lens.\n"}
        started = self.continued_while_the_consult_waits({**self.answered, "session_id": "dir_1"}, "ok", lens)
        self.drive_bounded()
        self.assert_stopped("done")
        self.assert_the_launch_comes_next(started, "director-consult-1", "lens-1")
        self.assert_the_answer_arrived(self.claude_calls()[4])

    def test_a_notice_is_acknowledged_in_its_own_conversation(self):
        # Held back, the acknowledgement would be lost, and a design-phase job would go to a fallback instead.
        self.set_state(PHASE="design", STEP="2 design", DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes",
                       LAST_JOB="start")
        reply, note = self.relay / "001-from-user.md", self.relay / "002-notice.md"
        reply.write_text("Approach A\n", encoding="utf-8")
        note.write_text("A notice.\n", encoding="utf-8")
        runbox.emit(self.run_dir, "RELAY", str(self.relay / "001-to-user.md"))
        self.answer("reply-file", str(reply))
        self.claude(OVERLOADED)
        self.paused_as_it_waits()
        self.attach_after_an_update()
        routed = []

        def result(d, saved):
            routed.append(Path(saved).read_text(encoding="utf-8").splitlines()[0])
            raise driver.Stop("done")

        self.claude({"do": "response", "text": f"RESULT: NOTIFY {note}\n", "session_id": "dir_1"}, "ok",
                    {"do": "response", "text": "RESULT: COMMITTED\n", "session_id": "dir_1"})
        started = self.started()
        with unittest.mock.patch.object(stations, "director_result", result):
            self.drive_bounded()
        self.assert_stopped("done")
        self.assert_the_launch_comes_next(started, "director-reply", "director-notify-ack")
        acknowledged = self.claude_calls()[3]
        self.assertEqual((acknowledged["resume"], acknowledged["prompt"].split()[0], routed),
                         ("dir_1", "SHOWN.", ["RESULT: COMMITTED"]), self.output)

    def test_a_notice_whose_acknowledgement_is_held_back_is_acknowledged_on_the_next_start(self):
        # The reply that led to the notice was the retry of a limited call, and the switch is off: the acknowledgement
        # is held back by the stop that follows the retry, and must still reach the conversation once continued.
        self.set_state(PHASE="design", STEP="2 design", DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes",
                       LAST_JOB="start", AFTER_LIMIT="stop")
        reply, note = self.relay / "001-from-user.md", self.relay / "002-notice.md"
        reply.write_text("Approach A\n", encoding="utf-8")
        note.write_text("A notice.\n", encoding="utf-8")
        runbox.emit(self.run_dir, "RELAY", str(self.relay / "001-to-user.md"))
        self.answer("reply-file", str(reply))
        self.claude(OVERLOADED)
        self.paused_as_it_waits()
        runbox.request(self.run_dir, "attach", session="another")
        self.claude({"do": "response", "text": f"RESULT: NOTIFY {note}\n", "session_id": "dir_1"})
        self.drive_bounded()
        self.assert_stopped("limit")
        self.assertEqual((len(self.claude_calls()), self.st("LAST_DIRECTOR_RESULT").split()[0]), (2, "NOTIFY"),
                         self.output)
        routed = []

        def result(d, saved):
            routed.append(Path(saved).read_text(encoding="utf-8").splitlines()[0])
            raise driver.Stop("done")

        runbox.beat(self.run_dir)
        self.claude("ok", {"do": "response", "text": "RESULT: COMMITTED\n", "session_id": "dir_1"})
        with unittest.mock.patch.object(stations, "director_result", result):
            self.drive_bounded()
        self.assert_stopped("done")
        acknowledged = [c for c in self.claude_calls() if c["prompt"].startswith("SHOWN.")]
        self.assertEqual(([c["resume"] for c in acknowledged], routed), (["dir_1"], ["RESULT: COMMITTED"]),
                         self.output)

    def test_a_relay_answer_held_back_at_its_launch_reaches_the_flight_director_on_the_next_start(self):
        # The owed test launch before the reply meets a limit, and its retry leaves the stop that follows a limit due:
        # the reply is not sent, and the next start must send it, not take the relay as answered and resume the job
        # without it.
        self.set_state(PHASE="design", STEP="2 design", DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes",
                       DIRECTOR_PAIR=PAIR, LAST_JOB="start", LAST_JOB_INPUT="none", AFTER_LIMIT="stop")
        reply, relay = self.relay / "001-from-user.md", self.relay / "001-to-user.md"
        reply.write_text("Approach A\n", encoding="utf-8")
        relay.write_text("Which?\n", encoding="utf-8")
        runbox.emit(self.run_dir, "RELAY", str(relay))
        self.set_state(OPEN_RELAY=str(relay))
        self.answer("reply-file", str(reply))
        self.attach_after_an_update()
        self.claude(OVERLOADED, "ok")
        self.drive_bounded()
        self.assert_stopped("limit")
        self.assertEqual(len(self.claude_calls()), 2, self.output)
        routed = []

        def result(d, saved):
            routed.append(Path(saved).read_text(encoding="utf-8").splitlines()[0])
            raise driver.Stop("done")

        runbox.beat(self.run_dir)
        self.claude({"do": "response", "text": "RESULT: COMMITTED\n", "session_id": "dir_1"})
        with unittest.mock.patch.object(stations, "director_result", result):
            self.drive_bounded()
        self.assert_stopped("done")
        replied = self.claude_calls()[-1]
        self.assertEqual((len(self.claude_calls()), replied["resume"], routed), (3, "dir_1", ["RESULT: COMMITTED"]),
                         self.output)
        self.assertIn("Approach A", replied["prompt"])

    def test_a_set_up_job_is_not_held_back_so_its_failure_is_counted_once(self):
        # Held back, the set-up would run again from item 2, and its baseline would count the second failure twice.
        manifest = self.commit_plan(VERIFY_1="false")
        self.set_state(STEP="3 setup", FLIGHT_MANIFEST=str(manifest))
        following = self.relay / "001-to-user.md"
        following.write_text("Which fix?\n", encoding="utf-8")
        self.claude(OVERLOADED)  # the first baseline-failed job is limited
        self.paused_as_it_waits()
        self.attach_after_an_update()
        self.claude({"do": "response", "text": "RESULT: FLIGHT_MANIFEST_FIXED\n"}, "ok",
                    {"do": "response", "text": f"RESULT: RELAY {following}\n", "session_id": "setup_1"})
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual((self.st("BASELINE_FAILS"), self.items()[-1], self.st("RESUME_PROBE_OWED")),
                         ("2", ("RELAY", [str(following)]), None), self.output)

    def test_a_stop_that_comes_first_leaves_the_launch_to_the_next_start(self):
        # Rows 3 and 4 stop the run before row 5, so nothing is done about the owed launch before those stops. The
        # harness versions are unchanged here: made early, the launch would be paid without a worker to show for it.
        for after, listens, reason in (("stop", True, "limit"), ("continue", False, "unattended")):
            with self.subTest(reason):
                if reason != "limit":
                    self.doCleanups()
                    self.setUp()
                self.set_state(AFTER_LIMIT=after)
                self.claude("ask", OVERLOADED)
                self.paused_as_it_waits()
                runbox.request(self.run_dir, "attach", session="another")
                self.claude(self.answered)
                real = driver.Driver.wait_out

                def wait_out(d):
                    if not listens:
                        runbox.beat(d.run_dir, now=time.time() - 700)  # the session stopped listening during the wait
                    real(d)

                with unittest.mock.patch.object(driver.Driver, "wait_out", wait_out):
                    self.drive_bounded()
                self.assert_stopped(reason)
                self.assertEqual((len(self.claude_calls()), self.st("RESUME_PROBE_OWED")), (3, "yes"), self.output)
                # The stop came after the loop took the answer: the question stays open with it, and continued, the
                # Crew that asked gets it, without asking the Flight Director again.
                self.assertEqual((self.st("LOOP_01"), self.st("TASK_ASK_CONV_01"), self.st("TASK_ASK_ANSWER_01")),
                                 ("consult", "sess_1", str(self.answer_file)), self.output)
                runbox.beat(self.run_dir)
                self.claude("commit", "pass", "pass")
                self.drive_bounded()
                self.assert_stopped("done")
                self.assert_the_answer_arrived(self.claude_calls()[-3])
                self.assertEqual((len(self.claude_calls()), self.merged()), (6, ["01"]), self.output)

    def test_the_answer_goes_on_after_a_limit_at_the_launch_is_waited_out(self):
        started = self.continued_while_the_consult_waits(self.answered, OVERLOADED, "ok", "commit", "pass", "pass")
        self.drive_bounded()
        self.assert_stopped("done")
        probe_label = "probe-claude_opus_high-0"
        self.assertEqual(started[:4], ["director-consult-1", probe_label, probe_label, "01-implement"], self.output)
        self.assert_the_answer_arrived(self.claude_calls()[5])
        self.assertEqual((self.merged(), self.st("RESUME_PROBE_OWED")), (["01"], None), self.output)

    def test_the_answer_is_kept_when_the_launch_is_followed_by_a_limits_stop(self):
        # The switch is turned off while the launch waits for its own limit: the retried launch is the last worker, and
        # the answer is not given to a Crew that is not to start.
        started = self.continued_while_the_consult_waits(self.answered, OVERLOADED, "ok")
        real = driver.Driver.wait_out

        def wait_out(d):
            if d.state().get("USAGE_RETRY_CALL") == "probe resume":
                runbox.request(d.run_dir, "after-limit", ["stop"], session="test")
            real(d)

        with unittest.mock.patch.object(driver.Driver, "wait_out", wait_out):
            self.drive_bounded()
        self.assert_stopped("limit")
        self.assertEqual((len(started), self.st("LOOP_01"), self.st("TASK_ASK_CONV_01"), self.st("RESUME_PROBE_OWED")),
                         (3, "consult", "sess_1", None), self.output)
        runbox.beat(self.run_dir)
        self.claude(self.answered, "commit", "pass", "pass")
        self.drive_bounded()  # continued: the Flight Director is asked again, and the Crew gets its answer
        self.assert_stopped("done")
        self.assert_the_answer_arrived(self.claude_calls()[-3])


    def test_a_stop_during_the_launchs_wait_keeps_the_answer_and_the_launch_owed(self):
        reply, report = self.report_reply()
        self.overload_seconds(4)  # long enough that the launch's own wait reads the stop
        self.continued_while_the_consult_waits(self.answered, OVERLOADED, reply)
        real = driver.Driver.wait_out

        def wait_out(d):
            if d.state().get("USAGE_RETRY_CALL") == "probe resume":
                runbox.request(d.run_dir, "stop", session="test")
            real(d)

        with unittest.mock.patch.object(driver.Driver, "wait_out", wait_out):
            self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual((self.items()[-1], self.st("LOOP_01"), self.st("TASK_ASK_CONV_01"),
                          self.st("RESUME_PROBE_OWED")), (("DONE", [report]), "consult", "sess_1", "yes"), self.output)


class AnswersInTheFinalChecks(HandedOverBase):
    """The same for the final reviewer."""

    def stand_in_for_the_final_checks(self):
        pass  # the real ones

    def test_a_consult_answer_reaches_the_final_reviewer_that_asked(self):
        self.at_final_checks()
        self.stop_at_route("finish", "VERIFIED")
        started = self.continued_while_the_consult_waits(
            self.answered, "ok", {"do": "response", "text": "VERDICT: PASS\n"})
        self.drive_bounded()
        self.assert_stopped("done")
        self.assert_the_launch_comes_next(started, "director-consult-1", "final-review-1")
        self.assert_the_answer_arrived(self.claude_calls()[4])


class AfterTheRetryInTheFinalChecks(UsageBase):
    """The same in the final checks, whose one call goes on from the retried final review to the drift check."""

    paused_during_the_wait = AttachedDuringALimit.paused_during_the_wait
    attach_after_an_update = AttachedDuringALimit.attach_after_an_update
    started = AfterTheRetry.started
    assert_the_launch_comes_next = AfterTheRetry.assert_the_launch_comes_next
    drive_bounded = test_driver_run.Messages.drive_bounded

    def stand_in_for_the_final_checks(self):
        pass  # the real ones

    def test_it_comes_before_the_final_checks_next_worker(self):
        self.one_pair()
        self.at_final_checks()
        self.set_state(AFTER_LIMIT="continue", DRIFT_CHECK="yes")
        self.paused_during_the_wait()  # the final reviewer is limited
        self.attach_after_an_update()
        self.claude("pass", "ok", "pass")
        started = self.started()
        self.stop_at_route("finish", "DIRECTOR_JOB")  # drift-done
        self.drive_bounded()
        self.assert_stopped("done")
        self.assert_the_launch_comes_next(started, "final-review-2", "drift-2")  # drift-1 was held back


class TheOwedTestLaunch(UsageBase):
    """The test launch that an attach, read as a driver starts, owes the run after the harnesses changed is in the
    run's state until it has passed: a driver that stops or dies before it leaves it to any later one."""

    paused_during_the_wait = AttachedDuringALimit.paused_during_the_wait
    attach_after_an_update = AttachedDuringALimit.attach_after_an_update

    def setUp(self):
        super().setUp()
        self.one_task()

    def first_worker_of_a_plain_start(self):
        """A session starts a driver again, with no attach: the label of the first worker that is due. Unless that is
        a test launch, it is not started."""
        labels = []
        real = driver.Driver.launch_decision

        def launch_decision(d, label):
            labels.append(label)
            if not labels[0].startswith("probe-"):
                raise common.Halt("paused")
            return real(d, label)

        runbox.beat(self.run_dir)
        with unittest.mock.patch.object(driver.Driver, "launch_decision", launch_decision):
            self.drive()
        self.assertTrue(labels, f"no worker was due: {self.items()}\n{self.output}")
        return labels[0]

    def assert_owed_launch_comes_first(self):
        first = self.first_worker_of_a_plain_start()
        self.assertTrue(first.startswith("probe-"), f"{first} was due before the test launch\n{self.output}")

    def test_a_stop_for_nobody_listening_after_the_retry_leaves_it_to_the_next_start(self):
        self.set_state(AFTER_LIMIT="continue")
        self.paused_during_the_wait()
        self.attach_after_an_update()
        self.claude("commit")
        real = driver.Driver.wait_out

        def wait_out(d):
            runbox.beat(d.run_dir, now=time.time() - 700)  # the session stopped listening during the wait
            real(d)

        with unittest.mock.patch.object(driver.Driver, "wait_out", wait_out):
            self.drive()
        self.assert_stopped("unattended")
        self.assertEqual((len(self.claude_calls()), self.calls()), (2, []), self.output)  # the retry alone
        self.assert_owed_launch_comes_first()

    def test_a_driver_killed_during_the_wait_leaves_it_to_the_next_start(self):
        self.paused_during_the_wait()
        self.attach_after_an_update()
        proc = self.drive_process()
        attach = self.inbox()[-1]["n"]
        self.wait_until(lambda: self.st("INBOX_POS") == str(attach), "the attach to be read")
        proc.kill()
        proc.wait(timeout=20)
        self.claude("commit")
        runbox.beat(self.run_dir)
        self.drive()  # a plain start: the wait is finished and the round retried first
        self.assert_stopped("limit")
        self.assertEqual((len(self.claude_calls()), self.calls()), (2, []), self.output)
        self.assert_owed_launch_comes_first()

    def test_a_limit_at_it_is_paid_by_its_one_repeat(self):
        # Limited and waited out, the resume set's launch is repeated as it was made: with --if-changed and without
        # settling a step. That one call pays what the run owes, so no other follows it.
        self.one_pair()
        self.set_state(STEP="done", PHASE="done", DRIVER_CRASHES=1)
        self.attach_after_an_update()
        self.claude(OVERLOADED, "ok")
        calls, real = [], probe.run_advance

        def run_advance(r, set_name, one, moved=False, if_changed=False):
            calls.append((set_name, if_changed))
            return real(r, set_name, one, moved, if_changed)

        done = {"done": lambda d: (_ for _ in ()).throw(driver.Stop("done"))}
        with unittest.mock.patch.object(probe, "run_advance", run_advance), \
                unittest.mock.patch.dict(driver.STATIONS, done):
            self.drive()
        self.assert_stopped("done")
        self.assertEqual(calls, [("resume", True), ("resume", True)], self.output)
        self.assertEqual((len(self.claude_calls()), self.calls()), (2, []), self.output)  # one after the wait
        self.assertEqual((self.st("DRIVER_CRASHES"), self.st("RESUME_PROBE_OWED")), ("1", None), self.output)

    def test_it_is_owed_until_it_has_passed_and_no_longer(self):
        self.set_state(STEP="done", PHASE="done")
        done = {"done": lambda d: (_ for _ in ()).throw(driver.Stop("done"))}
        with unittest.mock.patch.dict(driver.STATIONS, done):
            self.attach_after_an_update()
            self.claude("fail", "fail")
            self.behave("fail", "fail")
            self.drive()
            self.assert_stopped("fatal")
            self.assertEqual(self.st("RESUME_PROBE_OWED"), "yes")
            for world in (self.world, self.claude_world):  # no failure is left for the next launches
                scripted = json.loads(world.read_text(encoding="utf-8"))
                world.write_text(json.dumps({**scripted, "behaviors": []}), encoding="utf-8")
            before = len(self.calls()) + len(self.claude_calls())
            self.drive()  # a plain start makes it again, and it passes
            self.assertGreater(len(self.calls()) + len(self.claude_calls()), before, self.output)
            self.assert_stopped("done")
            self.assertIsNone(self.st("RESUME_PROBE_OWED"))
            after = len(self.calls()) + len(self.claude_calls())
            self.set_state(PROBE_HARNESS_VERSIONS="older")
            self.drive()
            self.assertEqual(len(self.calls()) + len(self.claude_calls()), after, self.output)

    def start_alone(self, d):
        """Driver._start by itself, which Driver.run would also undo: its hooks are put back after the test."""
        hooks = common.launch_hook, common.strict_launch, common.yield_hook

        def restore():
            common.launch_hook, common.strict_launch, common.yield_hook = hooks

        self.addCleanup(restore)
        d._start({"pid": os.getpid(), "plugin": "x", "skill_dir": "x", "started": "x"})

    def test_it_is_recorded_with_the_request_that_owes_it(self):
        # In one write: a driver killed at any moment after it read the attach still leaves the launch owed.
        class Killed(BaseException):
            pass

        self.attach_after_an_update()
        real = common.Run.set

        def set_(run, **kv):
            real(run, **kv)
            if "INBOX_POS" in kv:
                raise Killed

        d = driver.Driver(self.state)
        with unittest.mock.patch.object(common.Run, "set", set_), self.assertRaises(Killed):
            self.start_alone(d)
        self.assertEqual(self.st("RESUME_PROBE_OWED"), "yes")

    def test_a_start_that_cannot_read_the_inbox_is_over_all_the_same(self):
        (self.run_dir / "inbox").mkdir(exist_ok=True)
        (self.run_dir / "inbox" / "0001.json").write_text('{"v": 1, "ki', encoding="utf-8")
        d = driver.Driver(self.state)
        with unittest.mock.patch.object(runbox, "READ_GRACE", 0.2), self.assertRaises(driver.Stop):
            self.start_alone(d)
        self.assertFalse(d.starting)  # an attach read after this is not a start's, and owes no test launch


if __name__ == "__main__":
    unittest.main()
