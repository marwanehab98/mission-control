"""Tests for scripts/autopilot.py, every command run as a subprocess, as a session runs it.
Run: bash tests/run_all.sh"""
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from driver_helpers import AUTOPILOT, SCRIPTS, DriverBase
from helpers import SKILL

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SKILL / "animation"))
import common  # noqa: E402
import deck  # noqa: E402
import driver  # noqa: E402
import runbox  # noqa: E402
import web  # noqa: E402

SWITCH = SCRIPTS / "switch.py"


class AutopilotBase(DriverBase):
    def start(self):
        """autopilot.py start, which must start a driver: its pid."""
        rc, last, lines = self.autopilot("start")
        self.assertEqual(rc, 0, lines)
        word, _, pid = last.partition(" ")
        self.assertEqual(word, "STARTED", lines)
        return int(pid)

    def expect(self, command, want, *args, env=None):
        """The command exits 0 with the status line want."""
        rc, last, lines = self.autopilot(command, *args, env=env)
        self.assertEqual((rc, last), (0, want), lines)
        return lines

    def idle(self):
        """Make the next driver stay alive without a worker."""
        self.set_state(STEP="idle")

    def wait_for_end(self, pid, reason):
        """Wait until the driver pid has stopped with this reason and let go of the run."""
        def ended():
            record = self.record() or {}
            return (record.get("pid"), record.get("state")) == (pid, "stopped") and runbox.driver_pid(self.run_dir) is None

        self.wait_until(ended, f"driver {pid} to stop")
        self.assertEqual(self.record()["reason"], reason, self.driver_log())

    def driver_log(self):
        log = self.run_dir / "logs" / "driver.log"
        return log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""

    def version_record(self, **fields):
        """driver.json as a driver of this version and folder writes it."""
        runbox.write_driver(self.run_dir, **{"pid": 4321, "plugin": driver.plugin_version(), "skill_dir": str(SKILL),
                                             **fields})


class Start(AutopilotBase):
    def test_start_launches_a_detached_driver(self):
        self.idle()
        pid = self.start()
        self.assertEqual(runbox.driver_pid(self.run_dir), pid, self.driver_log())
        parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        self.assertNotEqual(parent, str(os.getpid()))
        self.assertEqual(os.getsid(pid), pid)  # a process session of its own
        fds = Path(f"/proc/{pid}/fd")
        if fds.is_dir():  # Linux
            self.assertEqual(os.readlink(fds / "0"), os.devnull)
            self.assertEqual({os.readlink(fds / "1"), os.readlink(fds / "2")},
                             {str((self.run_dir / "logs" / "driver.log").resolve())})
        self.expect("start", f"RUNNING {pid}")
        self.assertEqual([p for p, _ in self.run_processes() if p == pid], [pid])

    def test_start_waits_for_an_exiting_driver(self):
        self.idle()
        self.version_record(state="stopped", reason="needs-user")
        self.hold_lock(1)
        began = time.monotonic()
        pid = self.start()
        self.assertGreaterEqual(time.monotonic() - began, 0.8)
        self.assertEqual(runbox.driver_pid(self.run_dir), pid, self.driver_log())

    def test_start_reports_another_version(self):
        this = driver.plugin_version()
        cases = [({"plugin": "0.0.1", "state": "running"}, f"VERSION_MISMATCH 0.0.1 {this}"),
                 ({"skill_dir": "/old/plugin", "state": "running"}, f"VERSION_MISMATCH {this} {this}"),
                 ({"plugin": "0.0.1", "state": "stopped", "reason": "done"}, f"VERSION_MISMATCH 0.0.1 {this}")]
        self.hold_lock()
        runbox.beat(self.run_dir, now=1000.0)
        for record, status in cases:
            with self.subTest(record=record):
                self.version_record(**record)
                before = (self.record(), runbox.read_listener(self.run_dir), self.st())
                self.expect("start", status)
                self.assertEqual((self.record(), runbox.read_listener(self.run_dir), self.st()), before)
                self.assertFalse((self.run_dir / "logs" / "driver.log").exists())
                self.assertEqual(self.run_processes(), [])

    def test_two_starts_at_the_same_moment_start_one_driver(self):
        self.idle()
        procs = [subprocess.Popen([sys.executable, "-I", str(AUTOPILOT), "start", "--state", str(self.state)],
                                  stdout=subprocess.PIPE, text=True) for _ in range(2)]
        lines = sorted(p.communicate(timeout=60)[0].strip().splitlines()[-1] for p in procs)
        self.assertEqual([p.returncode for p in procs], [0, 0], lines)
        pid = runbox.driver_pid(self.run_dir)
        self.assertEqual(lines, [f"RUNNING {pid}", f"STARTED {pid}"], self.driver_log())
        self.wait_until(lambda: [p for p, c in self.run_processes() if str(AUTOPILOT) in c] == [pid],
                        "the other driver to give up")

    def test_a_driver_that_stops_at_once_was_still_started(self):
        self.set_state(STEP="9 nowhere")
        pid = self.start()
        self.wait_for_end(pid, "error")
        self.assertEqual(self.items(), [("ERROR", ["UNROUTED state STEP=9 nowhere"])])

    def test_a_driver_that_does_not_start_is_reported(self):
        (self.run_dir / "driver.json").mkdir()  # the driver cannot record itself
        began = time.monotonic()
        self.expect("start", f"ERROR DRIVER_DID_NOT_START {self.run_dir / 'logs' / 'driver.log'}")
        self.assertLess(time.monotonic() - began, 8)  # it had ended: waiting longer could not help
        self.assertIn("Traceback", self.driver_log())

    def test_a_large_driver_log_is_set_aside_before_the_driver_starts(self):
        log = self.run_dir / "logs" / "driver.log"
        older = log.with_name("driver.log.1")
        self.set_state(STEP="done")
        for size, rotated in ((5 * 1024 * 1024, False), (5 * 1024 * 1024 + 1, True)):
            with self.subTest(size=size):
                older.write_text("an earlier one\n")
                log.write_bytes(b"x" * size)
                self.wait_for_end(self.start(), "done")
                self.assertEqual(older.stat().st_size, size if rotated else len("an earlier one\n"))
                self.assertEqual(log.stat().st_size < size, rotated)

    def test_start_listens_before_the_new_driver_s_first_worker(self):
        runbox.beat(self.run_dir, now=time.time() - 700)
        self.wait_for_end(self.start(), "done")
        self.assertEqual(len(self.calls()), 2)

    def test_after_a_pause_a_new_driver_carries_the_run_on(self):
        self.set_state(STEP="sleep")
        first = self.start()
        self.wait_until(lambda: len(self.calls()) == 1, "the worker")
        self.expect("pause", f"STOPPED {first}")
        self.set_state(TEST_SLEEP="2")
        second = self.start()
        self.assertNotEqual(second, first)
        self.wait_until(lambda: len(self.calls()) == 2, "the interrupted worker to start again")
        self.assertIsNone(self.st("DRIVER_CRASHES"))  # a pause is no crash
        self.wait_for_end(second, "done")


class Pause(AutopilotBase):
    def sleeping_driver(self):
        """A driver whose worker sleeps: (its pid, its worker's process group)."""
        self.set_state(STEP="sleep")
        pid = self.start()
        self.wait_until(lambda: len(self.calls()) == 1 and self.st("WORKER_PID"), "the worker")
        return pid, int(self.st("WORKER_PID"))

    def test_pause_stops_the_driver_and_its_worker(self):
        pid, worker = self.sleeping_driver()
        self.assertTrue(common._group_alive(worker))
        self.expect("pause", f"STOPPED {pid}")
        self.assertEqual(self.stopped(), ("stopped", "paused"), self.driver_log())
        self.wait_until(lambda: not common._group_alive(worker), "the worker to go")
        self.expect("pause", "IDLE")

    def test_switch_py_pause_still_works(self):
        pid, worker = self.sleeping_driver()
        r = subprocess.run([sys.executable, "-I", str(SWITCH), "--state", str(self.state), "pause"],
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, f"STOPPED {pid}"), r.stderr)
        self.assertEqual(self.stopped(), ("stopped", "paused"), self.driver_log())
        self.wait_until(lambda: not common._group_alive(worker), "the worker to go")


class Status(AutopilotBase):
    def snapshot(self):
        return {str(p.relative_to(self.run_dir)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in sorted(self.run_dir.rglob("*")) if p.is_file()}

    def test_status_changes_nothing(self):
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        runbox.request(self.run_dir, "after-limit", ["continue"])
        self.version_record(state="stopped", reason="needs-user")
        self.set_state(USAGE_WAIT_UNTIL="1795867200")
        for i in range(12):
            common.Run(self.state).log(f"event {i}")
        (self.run_dir / ".driver.lock").touch()
        before = self.snapshot()
        lines = self.expect("status", "STATUS")
        self.assertEqual(lines[:4], ["DRIVER stopped needs-user", "STEP t", "OPEN RELAY",
                                     "USAGE_WAIT_UNTIL 1795867200"])
        self.assertEqual([line.split(" ", 2)[2] for line in lines[4:-1]], [f"event {i}" for i in range(2, 12)])
        self.assertEqual(self.snapshot(), before)

    def test_status_names_the_driver_the_step_and_the_open_question(self):
        record = self.run_dir / "driver.json"
        cases = [("none", None, False), ("crashed", {"pid": 7, "state": "running"}, False),
                 ("crashed", "{half", False), ("stopped unattended", {"state": "stopped", "reason": "unattended"}, False),
                 ("running 7", {"pid": 7, "state": "running"}, True)]
        self.set_state(STEP=None)
        for want, content, held in cases:
            with self.subTest(want=want, content=content):
                record.unlink(missing_ok=True)
                if isinstance(content, dict):
                    runbox.write_driver(self.run_dir, **content)
                elif content:
                    record.write_text(content, encoding="utf-8")
                holder = self.hold_lock() if held else None
                lines = self.expect("status", "STATUS")
                self.assertEqual(lines, [f"DRIVER {want}", "STEP none", "OPEN none", "STATUS"])
                if holder:
                    self._end(holder)

    def test_status_names_the_port_of_a_deck_that_serves_the_run(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(web.Hub(), deck.ident(self.run_dir)))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        deck.save_port(self.run_dir, port)
        self.assertIn(f"DECK {port}", self.expect("status", "STATUS"))


class Usage(AutopilotBase):
    def test_bad_usage_exits_64(self):
        state = str(self.state)
        cases = [[], ["nonsense", "--state", state], ["start"], ["start", "--state"],
                 ["pause", "--state", state, "extra"], ["status", "--state", str(self.tmp / "no" / "state.json")]]
        for args in cases:
            with self.subTest(args=args):
                r = subprocess.run([sys.executable, "-I", str(AUTOPILOT), *args], capture_output=True, text=True)
                self.assertEqual(r.returncode, 64, r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(self.run_processes(), [])


class RunFolderWithASpace(AutopilotBase):
    def setUp(self):
        super().setUp()
        spaced = self.tmp / "a run folder"
        old = str(self.run_dir)
        self.run_dir.rename(spaced)
        self.run_dir, self.state = spaced, spaced / "state.json"
        s = {k: v.replace(old, str(spaced)) if isinstance(v, str) else v for k, v in self.st().items()}
        self.state.write_text(json.dumps(s), encoding="utf-8")

    def test_a_driver_runs_and_is_paused_in_a_folder_with_a_space(self):
        self.idle()
        pid = self.start()
        self.expect("start", f"RUNNING {pid}")
        self.assertIn(f"DRIVER running {pid}", self.expect("status", "STATUS"))
        self.expect("pause", f"STOPPED {pid}")
        self.assertEqual(self.stopped(), ("stopped", "paused"), self.driver_log())

    def test_the_log_s_path_is_quoted_in_a_status_line(self):
        (self.run_dir / "driver.json").mkdir()
        self.expect("start", f'ERROR DRIVER_DID_NOT_START "{self.run_dir / "logs" / "driver.log"}"')


if __name__ == "__main__":
    unittest.main()
