"""Tests for scripts/driver.py: the driver's life from start to stop.
Run: bash tests/run_all.sh"""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from driver_helpers import SCRIPTS, DriverBase
from helpers import RUN_TASK, SKILL, removed_after

sys.path.insert(0, str(SCRIPTS))
import common  # noqa: E402
import driver  # noqa: E402
import runbox  # noqa: E402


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
                                  "skill_dir": str(SKILL), "state": "running", "reason": "", "detail": ""})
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
