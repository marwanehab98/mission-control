"""Tests for scripts/driver.py: the driver's life from start to stop.
Run: bash tests/run_all.sh"""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from driver_helpers import SCRIPTS, DriverBase
from helpers import RUN_TASK, SKILL, removed_after

sys.path.insert(0, str(SCRIPTS))
import common  # noqa: E402
import driver  # noqa: E402
import runbox  # noqa: E402


def setUpModule():
    # These tests run a driver without the rules and deliveries of stations.py. Another test module run in the same
    # process imports it, which registers them in driver.py's tables, so they are set aside while these tests run.
    for table in (driver.RULES, driver.DELIVERIES):
        patcher = unittest.mock.patch.dict(table, clear=True)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


class Start(DriverBase):
    def test_unrouted_step_stops_with_an_error(self):
        self.set_state(STEP="9 nowhere")
        self.assertEqual(self.drive(), 0)
        self.assertEqual(self.stopped(), ("stopped", "error"), self.output)
        self.assertEqual(self.items(), [("ERROR", ["UNROUTED state STEP=9 nowhere"])])
        self.assertEqual(self.st("STATE_VERSION"), "2")

    def test_second_driver_is_busy(self):
        runbox.write_driver(self.run_dir, pid=1, state="stopped", reason="needs-user")
        runbox.emit(self.run_dir, "SAY", "before")
        self.hold_the_run()
        before = (self.st(), self.record(), self.outbox())
        rc, last, lines = self.autopilot("drive")
        self.assertEqual(rc, 0, lines)
        self.assertTrue(last.startswith("ERROR RUN_BUSY "), lines)
        self.assertEqual((self.st(), self.record(), self.outbox()), before)
        r = subprocess.run([sys.executable, "-I", str(RUN_TASK), "--state", str(self.state), "advance"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertTrue(r.stdout.strip().startswith("ERROR RUN_BUSY "), r.stdout)

    def test_a_bad_setting_stops_the_driver(self):
        with unittest.mock.patch.dict(os.environ, {"LISTEN_GRACE": "3601"}):
            self.assertEqual(self.drive(), 0)
        self.assertEqual(self.items(), [("ERROR", ["BAD_SETTING LISTEN_GRACE=3601 (allowed 1..3600)"])])
        self.assertEqual(self.stopped(), ("stopped", "error"))
        self.assertEqual(self.trace(), [])

    def test_a_question_nobody_answered_stops_the_driver_and_nothing_is_emitted_again(self):
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        before = self.outbox()
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual(self.outbox(), before)
        self.assertEqual(self.trace(), [])

    def test_the_driver_records_itself_while_it_runs(self):
        seen = {}

        def peek(d):
            seen["record"] = runbox.read_driver(d.run_dir)
            seen["call"] = json.loads((d.run_dir / ".call").read_text(encoding="utf-8"))
            raise driver.Stop("done", "peeked")

        driver.STATIONS["peek"] = peek
        self.set_state(STEP="peek")
        self.drive()
        record = seen["record"]
        started = datetime.datetime.fromisoformat(record.pop("started"))
        self.assertEqual(started.utcoffset(), datetime.timedelta(0))
        self.assertEqual(record, {"v": 1, "pid": os.getpid(), "plugin": driver.plugin_version(),
                                  "skill_dir": str(SKILL), "state": "running", "reason": "", "detail": "",
                                  "previous_reason": ""})
        # .call names the driver itself, which is how pause finds the process to stop.
        self.assertEqual((seen["call"]["pid"], seen["call"]["ended"]), (os.getpid(), False))
        after = self.record()
        self.assertEqual((after["state"], after["reason"], after["detail"], after["pid"]),
                         ("stopped", "done", "peeked", os.getpid()))
        self.assertEqual(after["plugin"], driver.plugin_version())

    def test_a_station_is_called_again_until_it_stops(self):
        calls = []

        def twice(d):
            calls.append(1)
            if len(calls) == 3:
                raise driver.Stop("done")

        driver.STATIONS["twice"] = twice
        self.set_state(STEP="twice more words")
        self.drive()
        self.assertEqual((len(calls), self.stopped()), (3, ("stopped", "done")))

    def test_what_a_station_raises_becomes_the_reason(self):
        def raising(exc):
            def station(d):
                raise exc
            return station

        cases = [(common.Halt("limit"), "limit", []),
                 (KeyError("TITLE"), "error", [("ERROR", ["KeyError: 'TITLE'"])]),
                 (ValueError("two\nlines"), "error", [("ERROR", ["ValueError: two lines"])])]
        for exc, reason, emitted in cases:
            with self.subTest(type(exc).__name__):
                driver.STATIONS["raise"] = raising(exc)
                self.set_state(STEP="raise")
                n = len(self.outbox())
                self.assertEqual(self.drive(), 0)
                self.assertEqual(self.stopped(), ("stopped", reason), self.output)
                self.assertEqual(self.items()[n:], emitted)
        self.assertIn("Traceback (most recent call last)", self.output)

    def test_sigterm_stops_the_driver_as_paused(self):
        self.set_state(STEP="idle")
        proc = self.drive_process()
        self.wait_until(lambda: "idle" in self.trace(), "the idle station")
        proc.terminate()
        self.assertEqual(proc.wait(timeout=20), 0, proc.output.read_text())
        self.assertEqual(self.stopped(), ("stopped", "paused"))

    def test_a_driver_records_why_the_one_before_it_stopped(self):
        seen = []

        def peek(d):
            seen.append(runbox.read_driver(d.run_dir))
            raise driver.Stop("done")

        driver.STATIONS["peek"] = peek
        self.set_state(STEP="peek")
        # A record that still says running is a driver that died: it gave no reason, whatever its record holds.
        for name, previous, want in (("paused", {"state": "stopped", "reason": "paused"}, "paused"),
                                     ("another reason", {"state": "stopped", "reason": "limit"}, "limit"),
                                     ("crashed", {"state": "running", "reason": "paused"}, "")):
            with self.subTest(name):
                runbox.write_driver(self.run_dir, pid=1, **previous)
                self.drive()
                self.assertEqual((seen[-1]["state"], seen[-1].get("previous_reason")), ("running", want), self.output)

    def test_a_moment_s_look_at_the_lock_does_not_turn_a_driver_away(self):
        # Another command that only looks whether a driver runs takes the lock for a moment.
        self.hold_lock(0.2)
        driver.STATIONS["done"] = lambda d: (_ for _ in ()).throw(driver.Stop("done"))
        self.set_state(STEP="done")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "done"), self.output)

    def test_a_signal_while_taking_hold_of_the_run_ends_quietly_and_writes_nothing(self):
        with unittest.mock.patch.object(common, "reap_orphan_worker", side_effect=common.Interrupted("SIGTERM")):
            self.assertEqual(self.drive(), 0)
        self.assertEqual((self.record(), self.outbox()), (None, []))

    def test_a_signal_while_the_stop_is_recorded_still_leaves_a_record(self):
        written = runbox.write_driver

        def interrupted_once(run_dir, **fields):
            if fields["state"] == "stopped" and fields["reason"] == "done":
                raise common.Interrupted("SIGTERM")
            written(run_dir, **fields)

        driver.STATIONS["done"] = lambda d: (_ for _ in ()).throw(driver.Stop("done"))
        self.set_state(STEP="done")
        with unittest.mock.patch.object(runbox, "write_driver", side_effect=interrupted_once):
            self.assertEqual(self.drive(), 0)
        self.assertEqual(self.stopped(), ("stopped", "paused"), self.output)

    def test_a_missing_state_file_is_refused_and_nothing_is_written(self):
        gone = self.tmp / "gone" / "state.json"
        out = subprocess.run([sys.executable, "-I", str(SCRIPTS / "autopilot.py"), "drive", "--state", str(gone)],
                             capture_output=True, text=True)
        self.assertEqual((out.returncode, out.stdout.strip()), (0, f"ERROR MISSING_FILE {gone}"), out.stderr)
        self.assertFalse(gone.parent.exists())


class Inbox(DriverBase):
    def setUp(self):
        super().setUp()
        self.set_state(STEP="done")

    def request(self, kind, *args, **kw):
        return runbox.request(self.run_dir, kind, args, **kw)

    def handovers(self):
        log = self.run_dir / "handovers.md"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def test_inbox_items_take_effect_in_order(self):
        relay = self.run_dir / "relay"
        first, second = str(relay / "001-from-user.md"), str(relay / "002-from-user.md")
        self.request("message", first)
        self.request("message", second)
        self.request("after-limit", "continue")
        self.request("attach", session="x:1")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "done"), self.output)
        self.assertEqual(driver.pending_messages(common.Run(self.state)), [first, second])
        self.assertEqual(self.st("PENDING_MESSAGES"), f"{first} {second}")
        self.assertEqual((self.st("AFTER_LIMIT"), self.st("LISTENER_LABEL"), self.st("INBOX_POS")),
                         ("continue", "x:1", "4"))
        [line] = self.handovers()
        stamp, rest = line.split(" ", 1)
        self.assertEqual(datetime.datetime.fromisoformat(stamp).utcoffset(), datetime.timedelta(0))
        self.assertEqual(rest, "none -> x:1; director=antigravity:big@high safety=antigravity:g@high "
                               "crew=antigravity:g@high; STEP=done")
        # handovers.md is its record: in progress.log it would be a raw label shown to the user, and wake wait.
        self.assertNotIn("hand-over", self.progress())
        log = self.run_dir / "mission-log.md"
        self.assertNotIn("hand-over", log.read_text(encoding="utf-8") if log.exists() else "")

    def test_an_item_is_read_once(self):
        self.request("attach", session="x:1")
        self.drive()
        self.drive()
        self.assertEqual(len(self.handovers()), 1)

    def test_a_hand_over_is_recorded_only_when_the_session_changes(self):
        for label in ("x:1", "x:1", "y:2"):
            self.request("attach", session=label)
        self.drive()
        self.assertEqual([h.split(" ", 1)[1].split(";")[0] for h in self.handovers()], ["none -> x:1", "x:1 -> y:2"])

    def test_answers_and_requests_are_kept_for_where_the_run_is(self):
        relay = runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        self.request("reply-file", "/r/001-from-user.md", answers=relay)
        self.request("reply-file", "/r/002-from-user.md", answers=relay)
        self.request("stop")
        self.request("fallback")
        d = driver.Driver(self.state)
        self.assertEqual((d.stop_requested, d.fallback_requested, d.answers), (False, False, {}))
        d.read_inbox()
        self.assertEqual((d.stop_requested, d.fallback_requested), (True, True))
        self.assertEqual({n: item["args"] for n, item in d.answers.items()}, {relay: ["/r/001-from-user.md"]})
        self.assertEqual(self.st("INBOX_POS"), "4")
        # A driver killed after reading them leaves them for the next one.
        next_driver = driver.Driver(self.state)
        self.assertEqual((next_driver.stop_requested, next_driver.fallback_requested), (True, True))
        next_driver.stop_requested = next_driver.fallback_requested = False
        self.assertEqual((d.stop_requested, d.fallback_requested), (False, False))
        self.request("attach", session="x:1")
        d.read_inbox()
        self.assertEqual((self.st("LISTENER_LABEL"), self.st("RESUME_PROBE_OWED")), ("x:1", None))  # not a start

    def test_message_paths_with_a_space_stay_apart(self):
        paths = ["/home/u/My Runs/relay/001-from-user.md", "/home/u/o'brien/002-from-user.md", "/plain/003.md"]
        for path in paths:
            self.request("message", path)
        self.drive()
        self.assertEqual(driver.pending_messages(common.Run(self.state)), paths)
        self.assertEqual(driver.pending_messages({}), [])

    def test_a_bad_record_stops_the_driver(self):
        for text in ('{"v": 1, "n": 1, "kind"', '{"v": 9, "n": 1, "kind": "stop"}'):
            with self.subTest(text=text):
                bad = self.run_dir / "inbox" / "0001.json"
                bad.parent.mkdir(exist_ok=True)
                bad.write_text(text, encoding="utf-8")
                n = len(self.outbox())
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "error"), self.output)
                self.assertEqual(self.items()[n:], [("ERROR", [f"BAD_RECORD {bad}"])])
                self.assertIsNone(self.st("INBOX_POS"))
                self.assertEqual(self.trace(), [])

    def test_a_bad_outbox_record_is_reported_by_name(self):
        bad = self.run_dir / "outbox" / "0001.json"
        bad.parent.mkdir(exist_ok=True)
        bad.write_text('{"v": 1, "n": 1, "kind": "SHOUT"}', encoding="utf-8")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "error"), self.output)
        self.assertEqual(json.loads((self.run_dir / "outbox" / "0002.json").read_text())["args"], [f"BAD_RECORD {bad}"])

    def test_the_inbox_is_read_again_when_a_station_returns(self):
        seen = []

        def send_then_look(d):
            seen.append(self.st("PENDING_MESSAGES"))
            if len(seen) == 2:
                raise driver.Stop("done")
            runbox.request(d.run_dir, "message", ["/r/001-from-user.md"])

        driver.STATIONS["send"] = send_then_look
        self.set_state(STEP="send")
        self.drive()
        self.assertEqual(seen, [None, "/r/001-from-user.md"])

    def test_the_task_loop_is_asked_to_yield_while_a_message_waits(self):
        asked = []

        def look(d):
            asked.append(common.yield_hook())
            runbox.request(d.run_dir, "message", ["/r/001-from-user.md"])
            d.read_inbox()
            asked.append(common.yield_hook())
            raise driver.Stop("done")

        driver.STATIONS["look"] = look
        self.set_state(STEP="look")
        self.drive()
        self.assertEqual(asked, [False, True], self.output)
        self.assertIsNone(common.yield_hook)  # the driver's hooks end with its life


class Listening(DriverBase):
    """Nobody listening: nothing new starts, while what runs finishes."""

    def beat_ago(self, seconds):
        runbox.beat(self.run_dir, now=time.time() - seconds)

    def test_fresh_beat_lets_workers_start(self):
        runbox.beat(self.run_dir)
        self.drive()
        self.assertEqual((self.trace(), len(self.calls())), (["t", "t2"], 2), self.output)
        self.assertEqual(self.stopped(), ("stopped", "done"))
        for label in ("t-worker", "t2-worker"):
            self.assertEqual((self.run_dir / "results" / f"{label}.md").read_text(), "OK\n")

    def test_stale_beat_stops_before_the_next_worker(self):
        self.beat_ago(700)
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "unattended"), self.output)
        self.assertEqual((self.calls(), self.st("STEP")), ([], "t"))
        self.assertRegex(self.progress(), r"(?m)\[progress\] driver stopped: no session has listened for 11 minutes$")
        self.assertIn(" driver stopped: no session has listened for 11 minutes\n",
                      (self.run_dir / "mission-log.md").read_text(encoding="utf-8"))
        self.assertEqual(self.outbox(), [])

    def test_a_worker_starts_until_the_beat_is_older_than_the_grace(self):
        beat = 1_000_000.0
        cases = [({}, 600, "done"), ({}, 601, "unattended"), ({"LISTEN_GRACE": "30"}, 31, "unattended"),
                 ({"LISTEN_GRACE": "3600"}, 700, "done")]
        for settings, silent, reason in cases:
            with self.subTest(settings=settings, silent=silent):
                self.set_state(STEP="t", LISTEN_GRACE=settings.get("LISTEN_GRACE"))
                runbox.beat(self.run_dir, now=beat)
                self.drive(clock=lambda: beat + silent)
                self.assertEqual(self.stopped(), ("stopped", reason), self.output)

    def test_a_run_no_session_ever_listened_to_starts_nothing(self):
        (self.run_dir / ".listener").unlink()
        self.drive()
        self.assertEqual((self.stopped(), self.calls()), (("stopped", "unattended"), []), self.output)
        self.assertIn("no session has listened for 10 minutes\n", self.progress())

    def test_a_running_worker_is_not_stopped(self):
        self.behave({"do": "response", "text": "slow but done\n", "sleep": 2})
        proc = self.drive_process()
        self.wait_until(lambda: len(self.calls()) == 1, "the first worker")
        self.beat_ago(700)
        self.assertEqual(proc.wait(timeout=30), 0, proc.output.read_text())
        self.assertEqual(self.stopped(), ("stopped", "unattended"), proc.output.read_text())
        self.assertEqual((self.run_dir / "results" / "t-worker.md").read_text(), "slow but done\n")
        self.assertEqual((self.st("STEP"), len(self.calls())), ("t2", 1))

    def test_a_driver_launches_only_pairs_with_a_recorded_launch_style(self):
        self.clear_styles("antigravity:g@high")
        self.drive()
        self.assertEqual(self.items(), [("ERROR", ["NOT_PROBED antigravity:g@high"])], self.output)
        self.assertEqual(self.calls(), [])
        self.assertIs(common.strict_launch, False)  # the driver's switches end with its life
        self.assertIsNone(common.launch_hook)


class StopRequests(DriverBase):
    def test_a_stop_item_goes_to_the_report_station(self):
        runbox.request(self.run_dir, "stop")
        self.drive()
        self.assertEqual((self.trace(), self.calls()), (["report"], []), self.output)
        self.assertTrue((self.run_dir / "reported").is_file())
        self.assertEqual(self.stopped(), ("stopped", "done"))

    def test_a_stop_read_as_a_worker_is_about_to_start_goes_to_the_report_station(self):
        def stop_then_work(d):
            runbox.request(d.run_dir, "stop")
            driver.STATIONS["t"](d)

        driver.STATIONS["stop-then-work"] = stop_then_work
        self.set_state(STEP="stop-then-work")
        self.drive()
        self.assertEqual((self.trace(), self.calls()), (["t", "report"], []), self.output)
        self.assertEqual(self.stopped(), ("stopped", "done"))

    def test_a_stop_comes_before_nobody_listening(self):
        def stop_then_work(d):
            runbox.beat(d.run_dir, now=time.time() - 700)  # nobody has listened for a while, and a stop arrives
            runbox.request(d.run_dir, "stop")
            driver.STATIONS["t"](d)

        driver.STATIONS["stop-then-work"] = stop_then_work
        self.set_state(STEP="stop-then-work")
        self.drive()
        self.assertEqual((self.trace(), self.calls()), (["t", "report"], []), self.output)
        self.assertEqual(self.stopped(), ("stopped", "done"))

    def test_the_report_can_start_its_own_workers_after_a_stop(self):
        runbox.request(self.run_dir, "stop")
        self.set_state(TEST_REPORT_WORKS="yes", TEST_REPORT_TURNS=2)
        self.drive()
        self.assertEqual((self.trace(), len(self.calls())), (["report", "report"], 2), self.output)
        self.assertEqual(self.stopped(), ("stopped", "done"))

    def test_a_stop_stays_requested_until_the_report_ends_the_run_or_asks_something(self):
        self.set_state(STEP="done")
        cases = [("done", False), ("needs-user", False), ("error", True), ("fatal", True)]
        for reason, kept in cases:
            with self.subTest(reason=reason):
                runbox.request(self.run_dir, "stop")
                d = driver.Driver(self.state)
                d.read_inbox()
                with unittest.mock.patch.dict(driver.STATIONS, {"report": lambda _d: (_ for _ in ()).throw(
                        driver.Stop(reason))}):
                    with self.assertRaises(driver.Stop):
                        d.where()
                self.assertEqual(d.stop_requested, kept)
                d.stop_requested = False

    def test_a_stop_request_survives_the_driver_that_read_it(self):
        self.set_state(STEP="read")
        proc = self.drive_process()
        self.wait_until(lambda: (self.record() or {}).get("state") == "running", "the driver")
        runbox.request(self.run_dir, "stop")
        self.wait_until(lambda: "read" in self.trace(), "the driver to read the request")
        proc.kill()
        proc.wait(timeout=10)
        self.drive()
        self.assertEqual(self.trace(), ["read", "report"], self.output)
        self.assertEqual(self.stopped(), ("stopped", "done"))

    def test_a_bad_record_met_as_a_worker_is_about_to_start_stops_the_driver(self):
        def bad_then_work(d):
            bad = d.run_dir / "inbox" / "0001.json"
            bad.parent.mkdir(exist_ok=True)
            bad.write_text('{"v": 1, "n"', encoding="utf-8")
            driver.STATIONS["t"](d)

        driver.STATIONS["bad-then-work"] = bad_then_work
        self.set_state(STEP="bad-then-work")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "error"), self.output)
        self.assertEqual(self.items(), [("ERROR", [f"BAD_RECORD {self.run_dir / 'inbox' / '0001.json'}"])])
        self.assertEqual(self.calls(), [])


class Crashes(DriverBase):
    def setUp(self):
        super().setUp()
        self.log = self.run_dir / "logs" / "driver.log"

    def kill_once_it_reaches(self, proc, station, times=1):
        self.wait_until(lambda: self.trace().count(station) == times, f"the {station} station, time {times}")
        proc.kill()
        proc.wait(timeout=10)

    def crash_prompts(self):
        return [item for item in self.outbox() if item["kind"] == "PROMPT"]

    def test_a_killed_driver_is_counted_and_the_second_crash_asks(self):
        self.set_state(STEP="sleep")
        first = self.drive_process()
        self.wait_until(lambda: len(self.calls()) == 1, "the first worker")
        first.kill()
        first.wait(timeout=10)
        self.assertEqual(self.stopped(), ("running", ""))
        orphan = int(self.st("WORKER_PID"))
        second = self.drive_process()
        self.wait_until(lambda: len(self.calls()) == 2, "the second driver's worker")
        self.assertEqual(self.st("DRIVER_CRASHES"), "1")
        self.assertEqual(self.stopped(), ("running", ""))
        self.assertEqual(self.crash_prompts(), [])
        self.assertFalse(common._group_alive(orphan), "the killed driver's worker still runs")
        second.kill()
        second.wait(timeout=10)
        third = self.drive_process()
        self.assertEqual(third.wait(timeout=30), 0, third.output.read_text())
        self.assertEqual(self.stopped(), ("stopped", "needs-user"))
        [prompt] = self.crash_prompts()
        self.assertEqual(prompt["args"][1:], ["retry", "stop"])
        self.assertEqual(Path(prompt["args"][0]).read_text(encoding="utf-8"),
                         "The run's driver stopped unexpectedly twice in a row, so it was not started a third time. "
                         f"Its log is {self.log}. If this follows every start, your harness may be stopping background "
                         'processes. Reply "retry" to start it again, or "stop" to end the run.\n')
        self.assertEqual((self.st("DRIVER_PROMPT"), self.st("DRIVER_CRASHES"), len(self.calls())), ("crash", "2", 2))

    def asked_after_two_crashes(self):
        """A driver that asked the crash prompt, as after a second crash in a row."""
        self.set_state(STEP="done", DRIVER_CRASHES=1)
        runbox.write_driver(self.run_dir, pid=1, state="running")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual([p["args"][1:] for p in self.crash_prompts()], [["retry", "stop"]])
        self.assertEqual(self.trace(), [])

    def test_retry_at_the_crash_prompt_resets_the_count(self):
        self.asked_after_two_crashes()
        self.answer("reply-word", "retry")
        self.drive()
        self.assertEqual((self.st("DRIVER_CRASHES"), self.st("DRIVER_PROMPT")), ("0", None), self.output)
        self.assertEqual((self.trace(), self.stopped()), (["done"], ("stopped", "done")))
        self.assertEqual(len(self.crash_prompts()), 1)

    def test_stop_at_the_crash_prompt_goes_to_the_report(self):
        self.asked_after_two_crashes()
        self.answer("reply-word", "stop")
        self.drive()
        self.assertEqual((self.trace(), self.stopped()), (["report"], ("stopped", "done")), self.output)

    def test_a_word_the_crash_prompt_does_not_take_is_an_error(self):
        self.asked_after_two_crashes()
        self.answer("reply-word", "later")
        self.drive()
        self.assertEqual(self.items()[-1], ("ERROR", ["UNROUTED prompt crash later"]), self.output)
        self.assertEqual((self.trace(), self.stopped()), ([], ("stopped", "error")))

    def test_a_question_that_is_open_keeps_the_crash_prompt_back(self):
        self.set_state(STEP="done", DRIVER_CRASHES=1)
        runbox.write_driver(self.run_dir, pid=1, state="running")
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        self.drive()
        self.assertEqual((self.stopped(), self.st("DRIVER_CRASHES")), (("stopped", "needs-user"), "2"), self.output)
        self.assertEqual([r["kind"] for r in self.outbox()], ["RELAY"])

    def test_a_crash_is_counted_only_after_a_driver_that_gave_no_reason(self):
        self.set_state(STEP="done")
        for previous, crashes in (("stopped", None), ("running", "1"), ("stopped", "1")):
            with self.subTest(previous=previous):
                runbox.write_driver(self.run_dir, pid=1, state=previous)
                self.drive()
                self.assertEqual(self.st("DRIVER_CRASHES"), crashes, self.output)

    def test_progress_lines_at_start_up_do_not_reset_the_count(self):
        self.set_state(STEP="logs")
        self.kill_once_it_reaches(self.drive_process(), "logs", 1)
        self.kill_once_it_reaches(self.drive_process(), "logs", 2)
        self.assertEqual(self.progress().count("the test station is at work"), 2)
        third = self.drive_process()
        self.assertEqual(third.wait(timeout=30), 0, third.output.read_text())
        self.assertEqual((self.stopped(), len(self.crash_prompts())), (("stopped", "needs-user"), 1))

    def test_a_settled_step_resets_the_count(self):
        self.set_state(STEP="settles")
        for times in (1, 2, 3):
            self.kill_once_it_reaches(self.drive_process(), "settles", times)
        self.assertEqual((self.st("DRIVER_CRASHES"), self.crash_prompts()), ("0", []))

    def test_a_worker_that_returns_its_result_settles_the_step(self):
        self.set_state(DRIVER_CRASHES=1)
        self.drive()
        self.assertEqual((self.st("DRIVER_CRASHES"), self.stopped()), ("0", ("stopped", "done")), self.output)


class Questions(DriverBase):
    """The question a run waits on, and handing its answer to what asked it."""

    def setUp(self):
        super().setUp()
        self.set_state(STEP="done")

    def answered(self):
        mark = self.run_dir / "answered"
        text = mark.read_text(encoding="utf-8") if mark.exists() else None
        mark.unlink(missing_ok=True)
        return text

    def ask_test(self, d, text="Pick one.", words=("yes", "no")):
        with self.assertRaises(driver.Stop) as got:
            d.ask("test", text, list(words))
        self.assertEqual(got.exception.reason, "needs-user")

    def test_the_driver_can_say_and_ask(self):
        d = driver.Driver(self.state)
        d.say("Merged task 01.")
        self.ask_test(d, "Go on?\n\n")
        say, prompt = self.outbox()
        self.assertEqual((say["kind"], say["args"], say["awaits"]), ("SAY", ["Merged task 01."], False))
        self.assertEqual((prompt["kind"], prompt["args"][1:], prompt["awaits"]), ("PROMPT", ["yes", "no"], True))
        self.assertEqual(Path(prompt["args"][0]).read_text(encoding="utf-8"), "Go on?\n")
        self.assertEqual(self.st("DRIVER_PROMPT"), "test")

    def test_an_answer_is_handed_to_the_prompt_that_asked_once(self):
        runbox.emit(self.run_dir, "RELAY", "/r/an-older-question-given-up.md")
        self.ask_test(driver.Driver(self.state))
        self.answer("reply-word", "no")
        self.drive()
        self.assertEqual((self.answered(), self.st("DRIVER_PROMPT")), ("no\n", None), self.output)
        self.drive()
        self.assertEqual((self.answered(), self.trace(), self.stopped()), (None, ["done"], ("stopped", "done")),
                         self.output)

    def test_an_answer_not_read_yet_leaves_the_question_waiting_for_the_next_driver(self):
        self.ask_test(driver.Driver(self.state))
        self.answer("reply-word", "yes")
        with self.assertRaises(driver.Stop) as got:
            driver.Driver(self.state).where()  # it has not read the inbox since the answer was written
        self.assertEqual((got.exception.reason, self.st("INBOX_POS")), ("needs-user", None))
        self.drive()
        self.assertEqual(self.answered(), "yes\n", self.output)

    def test_an_answer_read_by_a_driver_that_was_killed_is_handed_on_by_the_next(self):
        self.set_state(STEP="read", TEST_ASK="yes")
        proc = self.drive_process()
        self.wait_until(lambda: self.outbox(), "the question")
        self.answer("reply-word", "yes")
        self.wait_until(lambda: "read" in self.trace(), "the driver to read the answer")
        proc.kill()
        proc.wait(timeout=10)
        self.assertEqual(self.answered(), None)
        self.drive()
        self.assertEqual((self.answered(), self.stopped()), ("yes\n", ("stopped", "done")), self.output)

    def test_an_answer_no_route_takes_is_an_error(self):
        # Without stations.py, which routes them, answers to what the Flight Director and the loops ask have no route.
        for kind, request, args in (("RELAY", "reply-file", ["/r/001-from-user.md"]),
                                    ("LANDING", "landed", ["kept"]), ("PROMPT", "reply-word", ["retry"])):
            with self.subTest(kind=kind):
                n = len(self.outbox())
                runbox.emit(self.run_dir, kind, "/r/x.md", "retry")
                self.answer(request, *args)
                self.drive()
                self.assertEqual(self.items()[n + 1:], [("ERROR", [f"UNROUTED answer {kind}"])], self.output)
                self.assertEqual(self.stopped(), ("stopped", "error"))

    def test_a_loops_prompt_is_not_answered_by_a_prompt_the_driver_once_asked(self):
        self.set_state(DRIVER_PROMPT="crash")  # asked, and given up: a stop came instead of an answer

        def loop_prompt(d):
            d.emit("PROMPT", "/r/loop.md", "retry", "stop")
            raise driver.Stop("needs-user")

        driver.STATIONS["loop"] = loop_prompt
        self.set_state(STEP="loop")
        self.drive()
        self.assertIsNone(self.st("DRIVER_PROMPT"))
        self.answer("reply-word", "stop")
        self.drive()
        self.assertEqual(self.items()[-1], ("ERROR", ["UNROUTED answer PROMPT"]), self.output)
        self.assertEqual(self.trace(), [])


class PluginVersion(unittest.TestCase):
    def test_version_comes_from_the_manifest_then_the_version_file(self):
        cases = [
            ("manifest", {"plugin.json": '{"version": "2.3.4"}', "VERSION": "commit abc\n"}, "2.3.4"),
            ("installed without a manifest", {"VERSION": "commit abc123\nsubject x\n"}, "commit abc123"),
            ("half written manifest", {"plugin.json": '{"version": "2.', "VERSION": "commit def\n"}, "commit def"),
            ("manifest without a version", {"plugin.json": '{"name": "x"}'}, "unknown"),
            ("empty version file", {"VERSION": ""}, "unknown"),
            ("neither", {}, "unknown"),
        ]
        for name, files, want in cases:
            with self.subTest(name):
                root = Path(removed_after(self, tempfile.mkdtemp(prefix="mc plugin ")))
                for file, text in files.items():
                    (root / file).write_text(text, encoding="utf-8")
                with unittest.mock.patch.object(driver, "plugin_root", return_value=root):
                    self.assertEqual(driver.plugin_version(), want)

    def test_a_stop_takes_only_the_recorded_reasons(self):
        for reason in runbox.STOP_REASONS:
            self.assertEqual(driver.Stop(reason).reason, reason)
        with self.assertRaises(ValueError):
            driver.Stop("finished")

    def test_the_plugin_root_holds_the_scripts(self):
        self.assertEqual(driver.plugin_root(), SKILL)


if __name__ == "__main__":
    unittest.main()
