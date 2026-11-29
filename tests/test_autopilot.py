"""Tests for scripts/autopilot.py, every command run as a subprocess, as a session runs it. A few call into the module:
to hold one command in the window another could slip into, when two run at the same moment, and to label a session no
harness is found for.
Run: bash tests/run_all.sh"""
import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
from http.server import ThreadingHTTPServer
from pathlib import Path

from driver_helpers import AUTOPILOT, DECK, SCRIPTS, DriverBase
from helpers import SKILL
from test_runbox import a_look_under_way

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SKILL / "animation"))
import autopilot  # noqa: E402
import common  # noqa: E402
import deck  # noqa: E402
import driver  # noqa: E402
import harnesses  # noqa: E402
import runbox  # noqa: E402
import switch  # noqa: E402
import watch  # noqa: E402
import web  # noqa: E402

SWITCH = SCRIPTS / "switch.py"
SESSION = {harnesses.SESSION_OVERRIDE: "claude"}  # makes a session command's label the same wherever the tests run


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
            recorded = (record.get("pid"), record.get("state")) == (pid, "stopped")
            return recorded and runbox.driver_pid(self.run_dir) is None

        self.wait_until(ended, f"driver {pid} to stop")
        self.assertEqual(self.record()["reason"], reason, self.driver_log())

    def driver_log(self):
        log = self.run_dir / "logs" / "driver.log"
        return log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""

    def version_record(self, **fields):
        """driver.json as a driver of this version and folder writes it."""
        runbox.write_driver(self.run_dir, **{"pid": 4321, "plugin": driver.plugin_version(), "skill_dir": str(SKILL),
                                             **fields})

    def stopped_for(self, reason="needs-user"):
        """As a driver that stopped for this reason leaves the run."""
        self.version_record(state="stopped", reason=reason, detail="")

    def alive(self):
        """As a running driver leaves the run, with nothing that writes to it: the process holding its lock."""
        self.version_record(state="running", reason="", detail="")
        return self.hold_lock()

    def wait(self, *args, env=None):
        """autopilot.py wait, which must exit 0: its lines, the status last."""
        rc, _, lines = self.autopilot("wait", *args, env=env)
        self.assertEqual(rc, 0, lines)
        return lines

    def background(self, command, *args):
        """autopilot.py <command> started in the background."""
        proc = subprocess.Popen([sys.executable, "-I", str(AUTOPILOT), command, "--state", str(self.state), *args],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(self._end, proc)
        return proc

    def listening(self, *args):
        """A wait in the background, returned once it has begun to listen: it has beaten."""
        runbox.beat(self.run_dir, now=1000.0)
        proc = self.background("wait", *args)
        self.wait_until(lambda: runbox.read_listener(self.run_dir)["beat"] > 1000.0, "the wait to listen")
        return proc

    def lines_of(self, proc):
        out = proc.communicate(timeout=30)[0]
        self.assertEqual(proc.returncode, 0, out)
        return out.splitlines()

    def serve_the_run(self):
        """A deck of this run already up, served from this process: its port, saved for the run."""
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(web.Hub(), deck.ident(self.run_dir)))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        deck.save_port(self.run_dir, port)
        return port

    def relay_file(self, name="001-from-user.md"):
        """A reply as the session writes one into the run's relay folder."""
        path = self.run_dir / "relay" / name
        path.write_text("yes\n", encoding="utf-8")
        return path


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

    def test_a_killed_driver_is_not_reported_running_while_another_command_looks(self):
        # A driver killed outright leaves its record saying running. A start that looks at the run while a wait or a
        # status looks too must still find it free, and start a driver rather than name the dead one.
        self.version_record(state="running", reason="", detail="")
        (self.run_dir / ".driver.lock").touch()
        with unittest.mock.patch.object(autopilot, "launch_driver", return_value="STARTED 99") as launch, \
                a_look_under_way(lambda: autopilot.driver_free(self.run_dir)):
            self.assertEqual(autopilot.start_driver(self.state), "STARTED 99")
        launch.assert_called_once_with(self.state)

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
        until = time.strftime("%Y-%m-%d %H:%M", time.localtime(1795867200))
        self.assertEqual(lines[:4], ["DRIVER stopped needs-user", "STEP t", "OPEN RELAY", f"USAGE_WAIT_UNTIL {until}"])
        self.assertEqual([line.split(" ", 2)[2] for line in lines[4:-1]], [f"event {i}" for i in range(2, 12)])
        self.assertEqual(self.snapshot(), before)

    def test_status_shows_a_wait_time_it_cannot_read_as_it_is(self):
        for until in ("soon", "1e30", "nan"):
            with self.subTest(until=until):
                self.set_state(USAGE_WAIT_UNTIL=until)
                self.assertIn(f"USAGE_WAIT_UNTIL {until}", self.expect("status", "STATUS"))

    def test_status_names_the_driver_the_step_and_the_open_question(self):
        record = self.run_dir / "driver.json"
        cases = [("none", None, False), ("crashed", {"pid": 7, "state": "running"}, False),
                 ("crashed", "{half", False),
                 ("stopped unattended", {"state": "stopped", "reason": "unattended"}, False),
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
        port = self.serve_the_run()
        self.assertIn(f"DECK {port}", self.expect("status", "STATUS"))


class Decks(AutopilotBase):
    """start: the run's deck is started once, detached, and nothing waits on it."""

    def decks(self):
        """(pid, command line) of the decks running on this run."""
        return [(pid, command) for pid, command in self.run_processes() if str(DECK) in command]

    def served_port(self):
        port = deck.saved_port(self.run_dir)
        return port if port is not None and deck.serves_this_run(port, self.run_dir) else None

    def one_deck(self):
        """The deck that serves the run, once every other has given way: (pid, command line)."""
        self.wait_until(lambda: len(self.decks()) == 1 and self.served_port(), "one deck to serve the run")
        time.sleep(1)  # a second deck on its way would be there by now
        [found] = self.decks()
        self.assertIsNotNone(self.served_port())
        return found

    def test_start_starts_one_deck(self):
        self.idle()
        pid = self.start()
        self.expect("start", f"RUNNING {pid}")
        deck_pid, command = self.one_deck()
        self.assertIn(f"--deck {self.run_dir} --idle-exit 3600", command)
        self.assertEqual(os.getsid(deck_pid), deck_pid)  # a process session of its own, as the driver has
        fds = Path(f"/proc/{deck_pid}/fd")
        if fds.is_dir():  # Linux
            self.assertEqual({os.readlink(fds / "1"), os.readlink(fds / "2")},
                             {str((self.run_dir / "logs" / "deck.log").resolve())})
        self.expect("start", f"RUNNING {pid}")
        self.assertEqual(self.one_deck()[0], deck_pid)

    def test_the_deck_start_starts_serves_the_port_the_link_named(self):
        port = deck.free_port()
        deck.save_port(self.run_dir, port)  # as play.py --link does; nothing serves it yet
        self.idle()
        self.start()
        self.assertEqual(self.wait_until(self.served_port, "the deck"), port)

    def test_start_starts_no_deck_while_one_serves_the_run(self):
        port = self.serve_the_run()
        self.idle()
        self.start()
        self.assertFalse((self.run_dir / "logs" / "deck.log").exists())  # any deck started would have made it
        self.assertEqual((self.decks(), deck.saved_port(self.run_dir)), ([], port))

    def test_a_deck_that_cannot_start_holds_nothing_up(self):
        (self.run_dir / "logs" / "deck.log").mkdir()  # its output has nowhere to go
        self.idle()
        pid = self.start()
        self.expect("start", f"RUNNING {pid}")
        self.assertEqual(self.decks(), [])


class Waiting(AutopilotBase):
    """wait: the driver's messages to the session, each once and in order, and what to do once there are none."""

    def test_wait_delivers_each_item_once_in_order(self):
        for kind, text in (("SAY", "a"), ("NOTIFY", "/p/n.md"), ("SAY", "b"), ("RELAY", "/p/r.md")):
            runbox.emit(self.run_dir, kind, text)
        self.stopped_for()
        self.assertEqual(self.wait(), ["a", "NOTIFY /p/n.md"])
        self.assertEqual(self.wait(), ["b", "RELAY /p/r.md"])
        self.assertEqual(self.wait(), ["IDLE"])
        self.assertEqual(runbox.outbox_pos(self.run_dir), 4)

    def test_every_kind_of_message_has_its_status_line(self):
        cases = [(("NOTIFY", "/p/n.md"), "NOTIFY /p/n.md"),
                 (("RELAY", "/my runs/r.md"), 'RELAY "/my runs/r.md"'),
                 (("PROMPT", "/my runs/p.md", "retry", "stop"), 'PROMPT "/my runs/p.md" retry stop'),
                 (("SWITCH",), "SWITCH"),
                 (("LANDING", "/p/landing.md"), "LANDING /p/landing.md"),
                 (("DONE", "/p/report.md"), "DONE /p/report.md"),
                 (("FATAL", "/p/fatal.md"), "FATAL /p/fatal.md"),
                 (("ERROR", "BAD_SETTING LISTEN_GRACE=0 (allowed 1..3600)"),
                  "ERROR BAD_SETTING LISTEN_GRACE=0 (allowed 1..3600)")]
        self.stopped_for()
        for item, status in cases:
            with self.subTest(item=item):
                runbox.emit(self.run_dir, *item)
                self.assertEqual(self.wait(), [status])

    def test_wait_shows_each_milestone_once_then_what_the_driver_said(self):
        r = common.Run(self.state)
        r.log("01 impl dispatched antigravity:g@high")
        common.progress(r, "[worker +5s] 01-impl: says: reading the code")
        r.log("01 merged 0123456789abcdef")
        runbox.emit(self.run_dir, "SAY", "Task 01 is merged.")
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        header, *bullets, said, status = self.wait()
        self.assertEqual((header, said, status),
                         ("**Task 01 — Merged**", "Task 01 is merged.", "RELAY /r/001-to-user.md"))
        self.assertEqual([b.split("` ", 1)[1] for b in bullets],
                         ["Task 01: implementation started (`antigravity:g@high`)", "Task 01: merged at `0123456`"])
        self.assertEqual(json.loads((self.run_dir / ".wait.pos").read_text(encoding="utf-8")),
                         {"offset": (self.run_dir / "progress.log").stat().st_size})
        self.assertFalse((self.run_dir / ".watch.pos").exists())  # the standalone watch.py's own
        self.stopped_for("done")
        self.assertEqual(self.wait(), ["IDLE"])
        r.log("01 impl dispatched antigravity:g@high")
        header, bullet, status = self.wait()  # a driver that has ended, with nothing to wake for
        self.assertEqual((header, status), ("**Call finished**", "IDLE"))
        self.assertIn("implementation started", bullet)

    def test_wait_ends_with_running_for_say_only(self):
        self.alive()
        runbox.emit(self.run_dir, "SAY", "Setting up.")
        began = time.monotonic()
        self.assertEqual(self.wait("--batch", "1", "--wait", "60"), ["Setting up.", "RUNNING"])
        self.assertGreaterEqual(time.monotonic() - began, 1)
        self.assertEqual(runbox.outbox_pos(self.run_dir), 1)

    def test_what_a_stopped_driver_said_last_comes_with_its_stop(self):
        # A driver that says something and then stops (a "pause" reply, confirmed): no batch to wait out, since
        # nothing more can follow, and the stop, not RUNNING, ends the delivery.
        runbox.emit(self.run_dir, "SAY", "Paused, as you asked.")
        self.stopped_for("paused")
        began = time.monotonic()
        self.assertEqual(self.wait("--batch", "20", "--wait", "60"), ["Paused, as you asked.", "IDLE"])
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(runbox.outbox_pos(self.run_dir), 1)
        self.assertEqual(self.wait(), ["IDLE"])

    def test_wait_gathers_what_follows_a_waking_line_for_batch_seconds(self):
        self.alive()
        proc = self.listening("--batch", "3", "--wait", "60")
        r = common.Run(self.state)
        began = time.monotonic()
        r.log("01 gate exit=1 /r/gate.log")
        time.sleep(1)
        r.log("02 impl dispatched antigravity:g@high")  # routine: shown with the news, not news of its own
        lines = self.lines_of(proc)
        self.assertGreaterEqual(time.monotonic() - began, 3)
        self.assertEqual((lines[0], len(lines), lines[-1]), ("**Task 01 — Gate failed (exit 1)**", 4, "RUNNING"), lines)

    def test_a_message_written_while_wait_listens_is_delivered_at_once(self):
        self.alive()
        proc = self.listening("--wait", "60")
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        self.assertEqual(self.lines_of(proc), ["RELAY /r/001-to-user.md"])

    def test_wait_ends_for_quiet_after_wait_seconds(self):
        self.idle()
        self.start()
        began = time.monotonic()
        header, status = self.wait("--wait", "1")
        self.assertGreaterEqual(time.monotonic() - began, 1)
        self.assertEqual(status, "RUNNING")
        self.assertRegex(header, r"^\*\*Still running \(nothing new in progress\.log for [0-9.]+ minutes\)\*\*$")

    def test_a_quiet_check_in_shows_the_worker_s_latest_words(self):
        self.alive()
        r = common.Run(self.state)
        common.progress(r, "[worker +5s] 01-impl: says: half way through")
        common.progress(r, "[worker +6s] 01-impl: tool: grep")
        header, said, status = self.wait("--wait", "1")
        self.assertEqual(status, "RUNNING")
        self.assertRegex(header, r"^\*\*Still running \([0-9.]+m check-in\)\*\*$")
        self.assertTrue(said.endswith("`01-impl` (+5s): half way through"), said)

    def test_wait_does_not_end_for_quiet_during_a_usage_wait(self):
        self.alive()
        until = int(time.time()) - 3600  # a reset time already past is shown all the same
        self.set_state(USAGE_WAIT_UNTIL=until, WAIT_HOLD=3)
        note = f"Waiting for the usage limit to reset at {time.strftime('%H:%M', time.localtime(until))}."
        with self.subTest("quiet"):
            proc = self.listening("--wait", "1")
            began = time.monotonic()
            time.sleep(2)
            self.assertIsNone(proc.poll(), "the wait ended for quiet")
            self.assertEqual(self.lines_of(proc), [note, "RUNNING"])
            self.assertGreaterEqual(time.monotonic() - began, 2.5)
        with self.subTest("an outbox item"):
            self.set_state(WAIT_HOLD=60)
            proc = self.listening("--wait", "1")
            began = time.monotonic()
            runbox.emit(self.run_dir, "SWITCH")
            self.assertEqual(self.lines_of(proc)[-1], "SWITCH")
            self.assertLess(time.monotonic() - began, 10)

    def test_a_killed_wait_changes_nothing(self):
        self.alive()
        self.set_state(USAGE_WAIT_UNTIL=int(time.time()) + 600, WAIT_HOLD=60)
        runbox.set_outbox_pos(self.run_dir, runbox.emit(self.run_dir, "SAY", "delivered before"))

        def records():
            paths = [self.state, self.run_dir / ".outbox.pos", *sorted((self.run_dir / "outbox").iterdir())]
            return {p.name: p.read_bytes() for p in paths}

        before = records()
        proc = self.listening("--wait", "1")
        common.progress(common.Run(self.state), "[progress] a line worth a turn", milestone=True)
        time.sleep(1)
        proc.kill()
        self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
        self.assertEqual(records(), before)

    def test_a_reset_time_that_cannot_be_read_holds_nothing(self):
        self.alive()
        for until in ("soon", "1e30", "nan"):
            with self.subTest(until=until):
                self.set_state(USAGE_WAIT_UNTIL=until, WAIT_HOLD=60)
                lines = self.wait("--wait", "1")
                self.assertEqual((len(lines), lines[-1]), (2, "RUNNING"), lines)
                self.assertNotIn("usage limit", lines[0])

    def test_wait_reports_each_driver_state(self):
        record = self.run_dir / "driver.json"
        crashed = f"CRASHED {self.run_dir / 'logs' / 'driver.log'}"
        cases = [(None, crashed), ("{half", crashed), ({"state": "running", "reason": ""}, crashed),
                 ({"state": "stopped", "reason": "unattended"}, "STOPPED unattended"),
                 ({"state": "stopped", "reason": "limit"}, "STOPPED limit"),
                 *(({"state": "stopped", "reason": r}, "IDLE")
                   for r in ("paused", "needs-user", "done", "error", "fatal")),
                 ({"state": "stopped", "reason": "x"}, "ERROR UNKNOWN_STOP_REASON x")]
        for content, want in cases:
            with self.subTest(content=content):
                record.unlink(missing_ok=True)
                if isinstance(content, dict):
                    self.version_record(**content)
                elif content:
                    record.write_text(content, encoding="utf-8")
                self.assertEqual(self.wait(), [want])
        # A request the driver has not read comes before whatever the record says, until it has read it.
        n = runbox.request(self.run_dir, "after-limit", ["continue"])
        for content in ({"state": "running"}, {"state": "stopped", "reason": "needs-user"},
                        {"state": "stopped", "reason": "x"}):
            with self.subTest(pending=content):
                self.version_record(**content)
                self.assertEqual(self.wait(), ["STOPPED pending"])
        self.set_state(INBOX_POS=n)
        self.stopped_for()
        self.assertEqual(self.wait(), ["IDLE"])

    def test_wait_says_a_killed_driver_crashed(self):
        self.idle()
        pid = self.start()
        proc = self.listening("--wait", "60")
        os.kill(pid, signal.SIGKILL)
        self.assertEqual(self.lines_of(proc)[-1], f"CRASHED {self.run_dir / 'logs' / 'driver.log'}")

    def test_wait_listens_at_least_every_five_seconds(self):
        self.alive()
        gen = runbox.read_listener(self.run_dir)["gen"]
        self.listening("--wait", "60")
        first = runbox.read_listener(self.run_dir)["beat"]
        self.wait_until(lambda: runbox.read_listener(self.run_dir)["beat"] >= first + 4.5, "the next beat", timeout=8)
        self.assertEqual(runbox.read_listener(self.run_dir)["gen"], gen)

    def test_a_second_wait_is_watching(self):
        self.alive()
        first = self.listening("--wait", "60")
        self.assertFalse(switch.lock_free(self.run_dir / ".watch.lock"))  # the standalone watch.py's lock
        self.assertEqual(self.wait(), ["WATCHING"])
        self.assertIsNone(first.poll())

    def test_a_first_wait_shows_at_most_the_backlog(self):
        self.stopped_for("done")
        r = common.Run(self.state)
        for i in range(watch.BACKLOG + 5):
            r.log(f"event {i}")
        lines = self.wait()
        self.assertEqual((lines[1], len(lines)), ("- (5 earlier lines left out)", watch.BACKLOG + 3), lines)
        self.assertTrue(lines[-2].endswith(f" event {watch.BACKLOG + 4}"), lines)
        for i in range(watch.BACKLOG + 5):
            r.log(f"later {i}")
        lines = self.wait()  # not a first read: nothing is left out
        self.assertEqual(len(lines), watch.BACKLOG + 7, lines)
        self.assertNotIn("left out", "\n".join(lines))

    def test_a_position_that_cannot_be_read_is_taken_for_the_start(self):
        self.stopped_for("done")
        common.Run(self.state).log("the first event")
        for text in ("{half", '{"offset": "7"}', '{"offset": -3}', "[1]"):
            with self.subTest(text=text):
                (self.run_dir / ".wait.pos").write_text(text, encoding="utf-8")
                self.assertIn("the first event", "\n".join(self.wait()))

    def test_a_message_still_being_written_is_waited_for(self):
        box = self.run_dir / "outbox"
        box.mkdir()
        record = json.dumps({"v": 1, "n": 1, "kind": "RELAY", "args": ["/r/x.md"], "awaits": True})
        (box / "0001.json").write_text(record[:10], encoding="utf-8")
        later = threading.Timer(0.7, (box / "0001.json").write_text, [record])
        later.start()
        self.addCleanup(later.cancel)
        self.stopped_for()
        self.assertEqual(self.wait(), ["RELAY /r/x.md"])

    def test_a_message_that_stays_unreadable_is_reported(self):
        box = self.run_dir / "outbox"
        box.mkdir()
        (box / "0001.json").write_text('{"v": 1, "n": 1, "ki', encoding="utf-8")
        self.stopped_for()
        self.assertEqual(self.wait(), [f"ERROR BAD_RECORD {box / '0001.json'}"])
        self.assertEqual(runbox.outbox_pos(self.run_dir), 0)

    def test_wait_refuses_a_setting_outside_its_range(self):
        self.expect("wait", "ERROR BAD_SETTING LISTEN_GRACE=0 (allowed 1..3600)", env={"LISTEN_GRACE": "0"})
        self.set_state(WAIT_HOLD="7201")
        self.expect("wait", "ERROR BAD_SETTING WAIT_HOLD=7201 (allowed 1..7200)")


class Attaching(AutopilotBase):
    """attach: another session carries the run on, and the one that followed it stops."""

    def test_attach_makes_this_session_the_one_that_listens(self):
        runbox.beat(self.run_dir, now=1000.0)
        gen = runbox.read_listener(self.run_dir)["gen"]
        lines = self.expect("attach", "ATTACHED", env=SESSION)
        self.assertEqual(lines, ["DRIVER none", "STEP t", "OPEN none", "ATTACHED"])
        listener = runbox.read_listener(self.run_dir)
        self.assertEqual(listener["gen"], gen + 1)
        self.assertLess(time.time() - listener["beat"], 10)
        [item] = self.inbox()
        self.assertEqual((item["kind"], item["args"], item["answers"], item["session"]),
                         ("attach", [], None, f"claude:{os.getpid()}"))
        self.assertIsNone(self.record())  # attach starts no driver; the session runs start next
        self.assertEqual(self.run_processes(), [])

    def test_a_session_no_harness_is_found_for_is_labelled_unknown(self):
        with unittest.mock.patch.object(harnesses, "session_evidence", return_value=(None, "nothing marks one")):
            self.assertEqual(autopilot.session_label(), f"unknown:{os.getppid()}")

    def test_attach_ends_a_running_wait_with_taken_over(self):
        self.alive()
        old = self.listening("--wait", "60")
        common.Run(self.state).log("01 merged 0123456789abcdef")  # a note the old session must not use up
        self.expect("attach", "ATTACHED")
        began = time.monotonic()
        self.assertEqual(self.lines_of(old), ["TAKEN_OVER"])
        self.assertLess(time.monotonic() - began, 2)
        runbox.emit(self.run_dir, "SAY", "after")
        lines = self.wait("--batch", "0")  # a wait started afterwards runs as any other
        self.assertEqual(lines[-2:], ["after", "RUNNING"], lines)
        self.assertIn("Task 01: merged", "\n".join(lines))

    def test_a_wait_still_waiting_its_turn_at_an_attach_is_taken_over_too(self):
        self.stopped_for()
        self.hold_lock(3, name=".watch.lock")  # an earlier wait of the same session, on its way out
        queued = self.background("wait")
        self.wait_until(lambda: self.has_open(queued.pid, self.run_dir / ".watch.lock"), "the wait to wait its turn")
        self.expect("attach", "ATTACHED")
        self.assertEqual(self.lines_of(queued), ["TAKEN_OVER"])

    @staticmethod
    def has_open(pid, path):
        """Whether the process has the file open; where /proc cannot say, a second is given for it to open it."""
        fds = Path(f"/proc/{pid}/fd")
        if not fds.is_dir():
            time.sleep(1)
            return True
        return any(os.readlink(fd) == str(path.resolve()) for fd in fds.iterdir())

    def test_attach_moves_delivery_back_to_the_open_question(self):
        self.set_state(STEP="done")
        runbox.emit(self.run_dir, "SAY", "a note")
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        self.stopped_for()
        self.assertEqual(self.wait(), ["a note", "RELAY /r/001-to-user.md"])
        self.assertEqual(self.wait(), ["IDLE"])
        lines = self.expect("attach", "ATTACHED")
        self.assertEqual(lines[:-1], ["DRIVER stopped needs-user", "STEP done", "OPEN RELAY"])
        before = self.outbox()
        self.assertEqual(self.drive(), 0)  # a driver started in between: it shows nothing again
        self.assertEqual((self.stopped(), self.outbox()), (("stopped", "needs-user"), before), self.output)
        lines = self.wait()
        self.assertEqual(lines[-1], "RELAY /r/001-to-user.md")
        self.assertNotIn("a note", lines)
        self.assertNotIn("hand-over", "\n".join(lines))  # recorded in handovers.md, not shown to the user
        self.assertEqual(len((self.run_dir / "handovers.md").read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(self.wait(), ["IDLE"])

    def test_attach_never_skips_what_was_not_delivered_yet(self):
        runbox.emit(self.run_dir, "SAY", "a note")
        question = runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        self.stopped_for()
        self.expect("attach", "ATTACHED")
        self.assertEqual(self.wait(), ["a note", "RELAY /r/001-to-user.md"])
        # An answered question is not shown again.
        runbox.request(self.run_dir, "reply-file", ["/r/001-from-user.md"], answers=question)
        self.assertEqual(self.expect("attach", "ATTACHED")[2], "OPEN none")
        self.assertEqual(self.wait(), ["STOPPED pending"])

    def test_attaches_at_the_same_moment_each_count(self):
        gen = runbox.read_listener(self.run_dir)["gen"]
        procs = [self.background("attach") for _ in range(3)]
        for proc in procs:
            self.assertEqual(self.lines_of(proc)[-1], "ATTACHED")
        self.assertEqual(runbox.read_listener(self.run_dir)["gen"], gen + 3)
        self.assertEqual(sorted(item["n"] for item in self.inbox()), [1, 2, 3])

    def test_attach_on_a_run_with_a_bad_record_changes_nothing(self):
        box = self.run_dir / "outbox"
        box.mkdir()
        (box / "0001.json").write_text('{"v": 9, "n": 1, "kind": "RELAY"}', encoding="utf-8")
        before = runbox.read_listener(self.run_dir)
        self.expect("attach", f"ERROR BAD_RECORD {box / '0001.json'}")
        self.assertEqual((runbox.read_listener(self.run_dir), self.inbox()), (before, []))

    def test_a_wait_about_to_deliver_gives_way_to_an_attach(self):
        """A delivery and a take-over take the same lock, so an attach comes before a delivery or after it."""
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        self.stopped_for()
        with autopilot.session_lock(self.run_dir):
            old = self.listening()
            time.sleep(1)  # it has found the question, and waits for the lock to deliver it
            self.assertIsNone(old.poll())
            runbox.bump_generation(self.run_dir)  # what an attach does while it holds the lock
        self.assertEqual(self.lines_of(old), ["TAKEN_OVER"])
        self.assertEqual(runbox.outbox_pos(self.run_dir), 0)
        self.assertFalse((self.run_dir / ".wait.pos").exists())

    def test_attach_waits_for_a_delivery_under_way(self):
        gen = runbox.read_listener(self.run_dir)["gen"]
        with autopilot.session_lock(self.run_dir):
            proc = self.background("attach")
            time.sleep(1.5)
            self.assertEqual((proc.poll(), runbox.read_listener(self.run_dir)["gen"], self.inbox()), (None, gen, []))
        self.assertEqual(self.lines_of(proc)[-1], "ATTACHED")
        self.assertEqual(runbox.read_listener(self.run_dir)["gen"], gen + 1)


class Replying(AutopilotBase):
    """reply: the user's answer to the open question, checked, written once, and a driver started to take it."""

    def setUp(self):
        super().setUp()
        self.set_state(STEP="done")

    def rejected(self, *args):
        """reply prints REJECTED, exits 0, writes no request and starts nothing: its status line."""
        before = (self.inbox(), self.record())
        rc, last, lines = self.autopilot("reply", *args)
        self.assertEqual(rc, 0, lines)
        self.assertTrue(last.startswith("REJECTED "), lines)
        self.assertEqual((self.inbox(), self.record()), before, args)
        self.assertEqual(self.run_processes(), [])
        return last

    def started(self, *args):
        """reply writes its request and starts a driver: the request, once that driver has ended."""
        rc, last, lines = self.autopilot("reply", *args, env=SESSION)
        self.assertEqual((rc, last.split()[0]), (0, "STARTED"), lines)
        pid = int(last.split()[1])
        self.wait_until(lambda: (self.record() or {}).get("pid") == pid and self.stopped()[0] == "stopped"
                        and runbox.driver_pid(self.run_dir) is None, "the driver to end")
        return self.inbox()[-1]

    def test_reply_is_checked(self):
        good = str(self.relay_file())
        for args in (["--file", good], ["--word", "retry"], ["--landed", "kept"]):
            self.assertEqual(self.rejected(*args), "REJECTED no question is open")
        outside = self.tmp / "outside.md"
        outside.write_text("yes\n", encoding="utf-8")
        link = self.run_dir / "relay" / "002-from-user.md"
        link.symlink_to(outside)
        (self.run_dir / "relay" / "folder").mkdir()
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        for args in (["--word", "retry"], ["--landed", "kept"], ["--file", str(outside)], ["--file", str(link)],
                     ["--file", str(self.run_dir / "relay" / "missing.md")],
                     ["--file", str(self.run_dir / "relay" / "folder")], ["--file", str(self.state)]):
            with self.subTest(args=args):
                self.rejected(*args)
        runbox.emit(self.run_dir, "PROMPT", "/r/prompt-1.md", "retry", "stop")
        for args in (["--word", "later"], ["--word", "retry stop"], ["--word", "/r/prompt-1.md"], ["--word", ""],
                     ["--word", "a\nb"], ["--file", good], ["--landed", "kept"]):
            with self.subTest(args=args):
                self.rejected(*args)
        self.answer("reply-word", "retry")  # answered already: nothing is open, not even the RELAY before it
        for args in (["--word", "stop"], ["--file", good]):
            self.assertEqual(self.rejected(*args), "REJECTED the question is answered already")
        # A good reply writes one request that answers the open question, and the driver it starts hands it on.
        self.set_state(DRIVER_PROMPT="test", INBOX_POS=len(self.inbox()), DELIVERED_ANSWER=len(self.outbox()))
        question = runbox.emit(self.run_dir, "PROMPT", "/r/prompt-2.md", "retry", "stop")
        before = self.inbox()
        item = self.started("--word", "retry")
        self.assertEqual(self.inbox(), [*before, item])
        self.assertEqual((item["kind"], item["args"], item["answers"], item["session"]),
                         ("reply-word", ["retry"], question, f"claude:{os.getpid()}"))
        self.assertEqual((self.run_dir / "answered").read_text(encoding="utf-8"), "retry\n")

    def test_a_relay_taken_over_by_a_fallback_is_not_open(self):
        # The driver wrote a taken-over item that answers the relay (stations.rule_fallback_first). The two boxes say no
        # question is open, so every command agrees with the driver without reading its state.
        relay = runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        runbox.request(self.run_dir, "taken-over", session="driver", answers=relay)
        runbox.set_outbox_pos(self.run_dir, relay)  # the session was shown the relay long ago
        late = self.relay_file()  # the user's late answer, as the session writes it
        outside = self.tmp / "outside.md"
        outside.write_text("yes\n", encoding="utf-8")
        self.assertIn("OPEN none", self.expect("status", "STATUS"))
        self.assertIn("OPEN none", self.expect("attach", "ATTACHED"))
        self.assertEqual(runbox.outbox_pos(self.run_dir), relay)  # no open question to move it back to
        self.expect("message", "QUEUED", "--file", str(late))
        for args in (["--word", "retry"], ["--landed", "kept"]):
            self.assertEqual(self.rejected(*args), "REJECTED no question is open")
        self.assertTrue(self.rejected("--file", str(outside)).startswith("REJECTED not a file in the run's relay"))
        # A session that asked status before the take-over still sends the late answer with reply --file: it goes to
        # the Flight Director as a message, since no conversation waits for an answer to this relay any more.
        self.alive()
        self.expect("reply", "RUNNING 4321", "--file", str(late))
        item = self.inbox()[-1]
        self.assertEqual((item["kind"], item["args"], item["answers"]), ("message", [str(late.resolve())], None))

    def test_landing_results_are_checked_for_the_run_s_repos(self):
        runbox.emit(self.run_dir, "LANDING", "/r/landing.md")
        for results in (["api:kept"], ["pr="], ["merged"], ["kept now"], ["pr=https://example.invalid/a b"]):
            with self.subTest(single=results):
                self.rejected("--landed", *results)
        self.set_state(REPOS="api web")
        for results in (["kept"], ["pr=https://example.invalid/1"], ["db:kept"], ["api:pr="], ["api:"],
                        ["api:kept", "web:merged"]):
            with self.subTest(multi=results):
                self.rejected("--landed", *results)

    def test_a_good_file_and_landing_name_what_they_answer(self):
        n = runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        path = self.relay_file()
        item = self.started("--file", os.path.relpath(path))  # the driver runs elsewhere: the whole path is written
        self.assertEqual((item["kind"], item["args"], item["answers"]), ("reply-file", [str(path.resolve())], n))
        self.set_state(REPOS="api web")
        n = runbox.emit(self.run_dir, "LANDING", "/r/landing.md")
        results = ["api:pr=https://example.invalid/pull/1", "web:merged-local"]
        item = self.started("--landed", *results)
        self.assertEqual((item["kind"], item["args"], item["answers"]), ("landed", results, n))

    def test_a_reply_during_the_drivers_exit_is_not_lost(self):
        self.set_state(DRIVER_PROMPT="test")
        runbox.emit(self.run_dir, "PROMPT", "/r/prompt-1.md", "yes", "no")
        self.stopped_for()  # the driver asked, and is on its way out, still holding the run
        self.hold_lock(1)
        began = time.monotonic()
        self.started("--word", "yes")
        self.assertGreaterEqual(time.monotonic() - began, 0.8)
        self.assertEqual((self.run_dir / "answered").read_text(encoding="utf-8"), "yes\n")

    def test_a_reply_a_driver_does_not_see_is_reported_pending(self):
        runbox.emit(self.run_dir, "PROMPT", "/r/prompt-1.md", "yes", "no")
        runbox.set_outbox_pos(self.run_dir, 1)  # the session has it already
        holder = self.alive()  # the driver asked and has not yet recorded that it stops
        self.expect("reply", "RUNNING 4321", "--word", "yes")
        self._end(holder)  # it ends without having read the reply
        self.assertEqual(self.wait(), ["STOPPED pending"])

    def test_two_replies_at_the_same_moment_leave_one_answer(self):
        runbox.emit(self.run_dir, "PROMPT", "/r/prompt-1.md", "retry", "stop")
        write = runbox.request

        def slow_write(*args, **kwargs):
            time.sleep(0.3)  # widens the time between the check and the write, in which the other reply checks
            return write(*args, **kwargs)

        answers = []

        def reply(word):
            answers.append(autopilot.cmd_reply(self.state, argparse.Namespace(file=None, word=word, landed=None))[-1])

        with unittest.mock.patch.object(runbox, "request", slow_write), \
                unittest.mock.patch.object(autopilot, "start", return_value="RUNNING 1"):
            threads = [threading.Thread(target=reply, args=(word,)) for word in ("retry", "stop")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        self.assertEqual(sorted(answers), ["REJECTED the question is answered already", "RUNNING 1"])
        self.assertEqual(len(self.inbox()), 1)


class Requests(AutopilotBase):
    """message and after-limit: requests that answer nothing and start nothing."""

    def test_message_queues_and_starts_nothing(self):
        path = self.relay_file()
        self.expect("message", "QUEUED", "--file", str(path), env=SESSION)
        [item] = self.inbox()
        self.assertEqual((item["kind"], item["args"], item["answers"], item["session"]),
                         ("message", [str(path.resolve())], None, f"claude:{os.getpid()}"))
        outside = self.tmp / "outside.md"
        outside.write_text("hello\n", encoding="utf-8")
        rc, last, lines = self.autopilot("message", "--file", str(outside))
        self.assertEqual((rc, last.split()[0]), (0, "REJECTED"), lines)
        runbox.emit(self.run_dir, "PROMPT", "/r/prompt-1.md", "yes", "no")
        self.expect("message", "QUEUED", "--file", str(path))
        runbox.emit(self.run_dir, "RELAY", "/r/001-to-user.md")
        rc, last, lines = self.autopilot("message", "--file", str(path))
        self.assertEqual((rc, last.split()[0]), (0, "REJECTED"), lines)
        self.assertEqual([i["kind"] for i in self.inbox()], ["message", "message"])
        self.assertEqual((self.record(), self.run_processes()), (None, []))

    def test_after_limit_is_queued(self):
        for word in ("continue", "stop"):
            self.expect("after-limit", "QUEUED", word)
        self.assertEqual([(i["kind"], i["args"]) for i in self.inbox()],
                         [("after-limit", ["continue"]), ("after-limit", ["stop"])])
        self.assertEqual((self.record(), self.run_processes()), (None, []))


class StopAndFallback(AutopilotBase):
    def started(self, command):
        rc, last, lines = self.autopilot(command)
        self.assertEqual((rc, last.split()[0]), (0, "STARTED"), lines)
        return int(last.split()[1])

    def was_paused(self, pid):
        self.assertIn(f"paused by the user: the running call (pid {pid}) was stopped", self.progress())

    def idle_at(self, times):
        self.wait_until(lambda: self.trace().count("idle") == times, "the driver to come to its station")

    def test_stop_and_fallback(self):
        self.idle()
        first = self.start()
        self.idle_at(1)
        second = self.started("stop")
        self.assertNotEqual(second, first)
        self.was_paused(first)
        self.assertEqual([i["kind"] for i in self.inbox()], ["stop"])
        self.wait_for_end(second, "done")  # the new driver went straight to the report station
        self.assertTrue((self.run_dir / "reported").is_file(), self.driver_log())
        third = self.start()
        self.idle_at(2)
        self.expect("fallback", "REJECTED not in the design phase")
        self.assertEqual((len(self.inbox()), runbox.driver_pid(self.run_dir)), (1, third))
        self.set_state(PHASE="design")
        fourth = self.started("fallback")
        self.assertNotEqual(fourth, third)
        self.was_paused(third)
        self.assertEqual([i["kind"] for i in self.inbox()], ["stop", "fallback"])
        self.wait_until(lambda: self.st("FALLBACK_REQUESTED") == "yes", "the new driver to read the request")

    def test_stop_without_a_running_driver_starts_one_for_the_report(self):
        self.wait_for_end(self.started("stop"), "done")
        self.assertTrue((self.run_dir / "reported").is_file(), self.driver_log())

    def test_nothing_is_started_when_the_pause_fails(self):
        other = subprocess.Popen(["sleep", "30"])  # not a script of the plugin, so pause signals nothing
        self.addCleanup(self._end, other)
        self.hold_lock()
        (self.run_dir / ".call").write_text(json.dumps({"id": "x", "pid": other.pid}), encoding="utf-8")
        self.set_state(PHASE="design")
        for command in ("stop", "fallback"):
            self.expect(command, f"ERROR NOT_A_RUN_SCRIPT pid={other.pid}")
        self.assertIsNone(other.poll())
        self.assertEqual((self.record(), (self.run_dir / "logs" / "driver.log").exists()), (None, False))
        self.assertEqual([i["kind"] for i in self.inbox()], ["stop", "fallback"])  # left for the next driver


class StateUntouched(AutopilotBase):
    def ended(self):
        self.wait_until(lambda: runbox.driver_pid(self.run_dir) is None, "the driver to end")

    def idle_driver(self):
        """A driver that takes none of the requests and questions so far, so that it stays in the idle station: its
        pid, once it is there."""
        self.ended()
        self.set_state(INBOX_POS=max((item["n"] for item in self.inbox()), default=None),
                       DELIVERED_ANSWER=max((item["n"] for item in self.outbox()), default=None),
                       STOP_REQUESTED=None, FALLBACK_REQUESTED=None)
        idle = self.trace().count("idle")
        pid = self.start()
        self.wait_until(lambda: self.trace().count("idle") > idle, "the driver to come to its station")
        return pid

    def test_no_subcommand_writes_the_state_while_a_driver_runs(self):
        self.set_state(PHASE="design", STEP="idle")
        relay = str(self.relay_file())
        # The drivers that stop and fallback start refuse this setting before they write anything to the state, so
        # whatever changes it would be the command's own doing.
        refused = {"LISTEN_GRACE": "0"}
        cases = [("start", [], None), ("wait", ["--wait", "1"], None), ("status", [], None),
                 ("reply", ["--word", "yes"], None), ("message", ["--file", relay], None),
                 ("after-limit", ["continue"], None), ("attach", [], None), ("stop", [], refused),
                 ("fallback", [], refused), ("pause", [], None)]
        idle = None
        for command, args, env in cases:
            with self.subTest(command=command):
                if idle is None or runbox.driver_pid(self.run_dir) != idle:
                    idle = self.idle_driver()
                if command == "reply":
                    runbox.emit(self.run_dir, "PROMPT", "/r/prompt-1.md", "yes", "no")
                before = (self.state.read_bytes(), self.state.stat().st_mtime_ns)
                rc, _, lines = self.autopilot(command, *args, env=env)
                self.assertEqual(rc, 0, lines)
                if env == refused:
                    self.ended()
                self.assertEqual((self.state.read_bytes(), self.state.stat().st_mtime_ns), before, lines)


class ExitCodes(AutopilotBase):
    def test_every_status_exits_zero(self):
        # A Flight Director job counts as open, so the driver keeps the queued message instead of sending it.
        self.set_state(STEP="idle", WAITING_ON="director")
        relay = str(self.relay_file())
        box = self.run_dir / "outbox"
        cases = [("wait", [], None, "CRASHED"), ("status", [], None, "STATUS"), ("pause", [], None, "IDLE"),
                 ("reply", ["--word", "x"], None, "REJECTED"), ("message", ["--file", relay], None, "QUEUED"),
                 ("after-limit", ["stop"], None, "QUEUED"), ("fallback", [], None, "REJECTED"),
                 ("wait", [], None, "STOPPED"), ("attach", [], None, "ATTACHED"),
                 ("wait", [], {"LISTEN_GRACE": "0"}, "ERROR"), ("start", [], None, "STARTED"),
                 ("start", [], None, "RUNNING"), ("wait", ["--wait", "1", "--batch", "1"], None, "RUNNING"),
                 ("pause", [], None, "STOPPED"), ("wait", [], None, "IDLE"), ("stop", [], None, "STARTED")]
        for command, args, env, word in cases:
            with self.subTest(command=command, status=word):
                rc, last, lines = self.autopilot(command, *args, env=env)
                self.assertEqual((rc, last.split()[0]), (0, word), lines)
        self.wait_until(lambda: runbox.driver_pid(self.run_dir) is None, "the report driver to end")
        box.mkdir(exist_ok=True)
        (box / "9999.json").write_text("{half", encoding="utf-8")
        self.expect("attach", f"ERROR BAD_RECORD {box / '9999.json'}")
        self.version_record(state="running", plugin="0.0.1")
        self.hold_lock()
        for command, word in (("start", "VERSION_MISMATCH"), ("stop", "ERROR")):
            with self.subTest(command=command, status=word):
                rc, last, lines = self.autopilot(command)
                self.assertEqual((rc, last.split()[0]), (0, word), lines)


class Usage(AutopilotBase):
    def test_bad_usage_exits_64(self):
        state = str(self.state)
        cases = [[], ["nonsense", "--state", state], ["start"], ["start", "--state"],
                 ["pause", "--state", state, "extra"], ["status", "--state", str(self.tmp / "no" / "state.json")],
                 ["reply", "--state", state], ["reply", "--state", state, "--word", "a", "--file", "b"],
                 ["reply", "--state", state, "--landed"], ["message", "--state", state],
                 ["after-limit", "--state", state], ["after-limit", "--state", state, "later"],
                 ["wait", "--state", state, "--wait", "soon"], ["wait", "--state", state, "--batch"], ["attach"],
                 ["fallback", "--state", str(self.tmp / "no" / "state.json")]]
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

    def test_wait_and_reply_work_on_paths_with_a_space(self):
        self.set_state(STEP="done")
        question = str(self.run_dir / "relay" / "001-to-user.md")
        n = runbox.emit(self.run_dir, "RELAY", question)
        self.version_record(state="running")
        self.assertEqual(self.wait(), [f'RELAY "{question}"'])
        self.assertEqual(self.wait(), [f'CRASHED "{self.run_dir / "logs" / "driver.log"}"'])
        answer = self.relay_file()
        rc, last, lines = self.autopilot("reply", "--file", str(answer))
        self.assertEqual((rc, last.split()[0]), (0, "STARTED"), lines)
        self.assertEqual([(i["kind"], i["args"], i["answers"]) for i in self.inbox()],
                         [("reply-file", [str(answer)], n)])
        self.wait_for_end(int(last.split()[1]), "error")  # no route takes a RELAY's answer yet


if __name__ == "__main__":
    unittest.main()
