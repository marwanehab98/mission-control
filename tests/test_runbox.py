"""Tests for runbox.py: the settings and the run folder's records."""
import contextlib
import datetime
import fcntl
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import SKILL, removed_after  # noqa: E402

SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
import common  # noqa: E402
import runbox  # noqa: E402


class Settings(unittest.TestCase):
    def test_setting_reads_environment_then_state_then_default(self):
        cases = [
            ({}, {}, 600),
            ({"LISTEN_GRACE": "30"}, {}, 30),
            ({"LISTEN_GRACE": 30}, {}, 30),
            ({"LISTEN_GRACE": "30"}, {"LISTEN_GRACE": "40"}, 40),
            ({"LISTEN_GRACE": "30"}, {"LISTEN_GRACE": ""}, 30),
            ({"LISTEN_GRACE": ""}, {"LISTEN_GRACE": ""}, 600),
            ({"LISTEN_GRACE": None}, {}, 600),
        ]
        for state, environ, want in cases:
            with self.subTest(state=state, environ=environ):
                self.assertEqual(runbox.setting("LISTEN_GRACE", state, environ), want)

    def test_setting_without_an_environ_reads_the_process_environment(self):
        with unittest.mock.patch.dict("os.environ", {"WAIT_HOLD": "12"}):
            self.assertEqual(runbox.setting("WAIT_HOLD", {}), 12)

    def test_every_setting_has_its_default_and_accepts_both_ends_of_its_range(self):
        table = {"LISTEN_GRACE": (600, 1, 3600), "WAIT_HOLD": (6900, 1, 7200), "USAGE_WAIT_MAX": (21600, 0, 691200),
                 "USAGE_RESET_MARGIN": (60, 0, 600), "OVERLOAD_RETRY_SECONDS": (300, 1, 3600)}
        self.assertEqual(sorted(runbox.SETTINGS), sorted(table))
        for name, (default, low, high) in table.items():
            with self.subTest(name=name):
                self.assertEqual(runbox.setting(name, {}, {}), default)
                self.assertEqual(runbox.setting(name, {}, {name: str(low)}), low)
                self.assertEqual(runbox.setting(name, {}, {name: str(high)}), high)
                for bad in (low - 1, high + 1):
                    with self.assertRaises(runbox.BadSetting):
                        runbox.setting(name, {}, {name: str(bad)})

    def test_setting_outside_its_range_is_named(self):
        cases = [
            ("LISTEN_GRACE", "3601", "ERROR BAD_SETTING LISTEN_GRACE=3601 (allowed 1..3600)"),
            ("WAIT_HOLD", "abc", "ERROR BAD_SETTING WAIT_HOLD=abc (allowed 1..7200)"),
            ("USAGE_RESET_MARGIN", "1.5", "ERROR BAD_SETTING USAGE_RESET_MARGIN=1.5 (allowed 0..600)"),
            ("WAIT_HOLD", "a\nb", "ERROR BAD_SETTING WAIT_HOLD=a b (allowed 1..7200)"),
        ]
        for name, value, line in cases:
            for state, environ in (({}, {name: value}), ({name: value}, {})):
                with self.subTest(value=value, state=state):
                    with self.assertRaises(runbox.BadSetting) as caught:
                        runbox.setting(name, state, environ)
                    self.assertEqual(str(caught.exception), line)

    def test_check_settings_covers_every_name(self):
        self.assertIsNone(runbox.check_settings({}, {}))
        for name in runbox.SETTINGS:
            for state, environ in (({}, {name: "-1"}), ({name: "-1"}, {})):
                with self.subTest(name=name, state=state):
                    with self.assertRaisesRegex(runbox.BadSetting, f"BAD_SETTING {name}=-1 "):
                        runbox.check_settings(state, environ)

    def test_the_overload_retry_is_the_setting_in_the_environment(self):
        with unittest.mock.patch.dict("os.environ", {"OVERLOAD_RETRY_SECONDS": "7"}):
            self.assertEqual(common.overload_retry_seconds(), 7)


class RunDir(unittest.TestCase):
    """A run folder whose path contains a space, as a user's can."""

    def setUp(self):
        self.run_dir = Path(removed_after(self, tempfile.mkdtemp(prefix="mc runbox "))) / "a run" / ".mission"
        self.run_dir.mkdir(parents=True)

    def raw(self, box, name, text):
        path = self.run_dir / box / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def names(self, box):
        return sorted(p.name for p in (self.run_dir / box).iterdir())


class Outbox(RunDir):
    def test_emit_numbers_from_one_and_marks_awaiting_kinds(self):
        self.assertEqual(runbox.OUTBOX_KINDS, ("SAY", "NOTIFY", "RELAY", "PROMPT", "SWITCH", "LANDING", "DONE",
                                               "FATAL", "ERROR"))
        for want, kind in enumerate(runbox.OUTBOX_KINDS, 1):
            with self.subTest(kind=kind):
                self.assertEqual(runbox.emit(str(self.run_dir), kind, "text", 3, Path("a b")), want)
                record = json.loads((self.run_dir / "outbox" / f"{want:04d}.json").read_text(encoding="utf-8"))
                at = datetime.datetime.fromisoformat(record.pop("at"))
                self.assertEqual(at.utcoffset(), datetime.timedelta(0))
                self.assertEqual(record, {"v": 1, "n": want, "kind": kind, "args": ["text", "3", "a b"],
                                          "awaits": kind in ("RELAY", "PROMPT", "LANDING")})
        self.assertEqual(self.names("outbox"), [f"{n:04d}.json" for n in range(1, 10)])

    def test_emit_rejects_an_unknown_kind(self):
        with self.assertRaises(ValueError):
            runbox.emit(self.run_dir, "SHOUT")
        self.assertEqual(runbox.outbox_after(self.run_dir, 0), [])

    def test_outbox_after_returns_whole_records_in_order(self):
        self.assertEqual(runbox.outbox_after(self.run_dir, 0), [])
        for i in range(1, 12):
            runbox.emit(self.run_dir, "SAY", f"line {i}")
        # What a driver killed in the middle of a write leaves behind is not a record, and takes no number.
        self.raw("outbox", ".0012.json-abc.tmp", '{"v": 1, "n"')
        got = runbox.outbox_after(self.run_dir, 8)
        self.assertEqual([(r["n"], r["args"]) for r in got], [(9, ["line 9"]), (10, ["line 10"]), (11, ["line 11"])])
        self.assertEqual(runbox.outbox_after(self.run_dir, 11), [])
        self.assertEqual(runbox.emit(self.run_dir, "SAY"), 12)

    def test_numbers_past_four_digits_keep_their_order(self):
        self.raw("outbox", "9999.json", json.dumps({"v": 1, "n": 9999, "kind": "SAY", "args": [], "awaits": False}))
        self.assertEqual(runbox.emit(self.run_dir, "SAY"), 10000)
        self.assertEqual([r["n"] for r in runbox.outbox_after(self.run_dir, 0)], [9999, 10000])

    def test_a_record_that_stays_unreadable_is_bad(self):
        path = self.raw("outbox", "0002.json", '{"v": 1, "n"')
        start = time.monotonic()
        with self.assertRaises(runbox.BadRecord) as caught:
            runbox.outbox_after(self.run_dir, 0)
        self.assertTrue(1.9 <= time.monotonic() - start < 10)
        self.assertEqual(caught.exception.path, path)

    def test_a_record_completed_in_time_is_read(self):
        path = self.raw("outbox", "0002.json", '{"v": 1, "n"')
        record = {"v": 1, "n": 2, "kind": "SAY", "args": [], "awaits": False, "at": "2026-11-28T00:00:00+00:00"}
        writer = threading.Timer(0.3, path.write_text, [json.dumps(record)])
        writer.start()
        self.addCleanup(writer.join)
        self.assertEqual(runbox.outbox_after(self.run_dir, 0), [record])

    def test_unknown_v_or_kind_is_bad(self):
        cases = [{"v": 2, "n": 1, "kind": "SAY"}, {"n": 1, "kind": "SAY"}, {"v": 1, "n": 1, "kind": "SHOUT"},
                 {"v": 1, "n": 1}, {"v": 1, "n": 1, "kind": ["SAY"]}, [1], "SAY"]
        for record in cases:
            with self.subTest(record=record):
                path = self.raw("outbox", "0001.json", json.dumps(record))
                start = time.monotonic()
                with self.assertRaises(runbox.BadRecord) as caught:
                    runbox.outbox_after(self.run_dir, 0)
                self.assertEqual(caught.exception.path, path)
                self.assertLess(time.monotonic() - start, 1.5)  # a whole record is not waited for

    def test_a_listing_that_misses_an_earlier_record_does_not_skip_it(self):
        for i in range(3):
            runbox.emit(self.run_dir, "SAY", i)
        # A folder listing taken while records are added may show 0003 and not 0002.
        with unittest.mock.patch("runbox.os.listdir", return_value=["0001.json", "0003.json"]):
            self.assertEqual([r["n"] for r in runbox.outbox_after(self.run_dir, 0)], [1, 2, 3])


# One session command: it says it is ready, waits for the start file so that all of them write at once, then asks.
REQUESTER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import runbox
run_dir, start, label = sys.argv[2], Path(sys.argv[3]), sys.argv[4]
Path(f"{start}.ready-{label}").touch()
deadline = time.monotonic() + 30
while not start.exists() and time.monotonic() < deadline:
    time.sleep(0.001)
print(runbox.request(run_dir, "message", [label], session=label))
"""


class Inbox(RunDir):
    def test_request_writes_one_whole_record_each_time(self):
        self.assertEqual(runbox.INBOX_KINDS, ("reply-file", "reply-word", "landed", "message", "after-limit", "stop",
                                              "fallback", "attach", "taken-over"))
        self.assertEqual(runbox.inbox_after(str(self.run_dir), 0), [])
        self.assertEqual(runbox.request(str(self.run_dir), "stop"), 1)
        self.assertEqual(runbox.request(self.run_dir, "reply-word", [Path("a b"), 7], session="s1", answers=4), 2)
        first, second = runbox.inbox_after(self.run_dir, 0)
        for record in (first, second):
            at = datetime.datetime.fromisoformat(record.pop("at"))
            self.assertEqual(at.utcoffset(), datetime.timedelta(0))
        self.assertEqual(first, {"v": 1, "n": 1, "kind": "stop", "args": [], "session": "", "answers": None})
        self.assertEqual(second, {"v": 1, "n": 2, "kind": "reply-word", "args": ["a b", "7"], "session": "s1",
                                  "answers": 4})
        self.assertEqual([r["n"] for r in runbox.inbox_after(self.run_dir, 1)], [2])
        self.assertEqual(self.names("inbox"), ["0001.json", "0002.json"])

    def test_request_takes_the_next_number_when_another_command_took_its_own(self):
        runbox.request(self.run_dir, "stop", session="first")
        # The second command listed the folder before the first one's record was there.
        with unittest.mock.patch("runbox.os.listdir", return_value=[]):
            self.assertEqual(runbox.request(self.run_dir, "attach", session="second"), 2)
        self.assertEqual([(r["n"], r["session"]) for r in runbox.inbox_after(self.run_dir, 0)],
                         [(1, "first"), (2, "second")])
        self.assertEqual(self.names("inbox"), ["0001.json", "0002.json"])

    def test_two_processes_get_two_numbers(self):
        start = self.run_dir.parent / "start"
        labels = [str(i) for i in range(8)]
        procs = [subprocess.Popen([sys.executable, "-I", "-c", REQUESTER, str(SCRIPTS), str(self.run_dir),
                                   str(start), label], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for label in labels]
        deadline = time.monotonic() + 30
        while len(list(start.parent.glob("start.ready-*"))) < 8 and time.monotonic() < deadline:
            time.sleep(0.01)
        start.touch()
        printed = {}
        for label, proc in zip(labels, procs):
            out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, err)
            printed[label] = int(out)
        self.assertEqual(self.names("inbox"), [f"{n:04d}.json" for n in range(1, 9)])
        records = runbox.inbox_after(self.run_dir, 0)
        self.assertEqual([r["n"] for r in records], list(range(1, 9)))
        # Each command's own record is under the number it was told.
        self.assertEqual({r["session"]: r["n"] for r in records}, printed)
        self.assertEqual({r["session"]: r["args"] for r in records}, {label: [label] for label in labels})

    def test_request_rejects_an_unknown_kind(self):
        with self.assertRaises(ValueError):
            runbox.request(self.run_dir, "SAY")
        self.assertEqual(runbox.inbox_after(self.run_dir, 0), [])

    def test_an_outbox_kind_in_the_inbox_is_bad(self):
        path = self.raw("inbox", "0001.json", json.dumps({"v": 1, "n": 1, "kind": "SAY"}))
        with self.assertRaises(runbox.BadRecord) as caught:
            runbox.inbox_after(self.run_dir, 0)
        self.assertEqual(caught.exception.path, path)


class OpenQuestion(RunDir):
    def test_open_question_is_the_last_awaiting_item_without_an_answer(self):
        self.assertIsNone(runbox.open_question(self.run_dir))
        runbox.emit(self.run_dir, "SAY", "one")
        self.assertIsNone(runbox.open_question(str(self.run_dir)))
        relay = runbox.emit(self.run_dir, "RELAY", "relay-001.md")
        say = runbox.emit(self.run_dir, "SAY", "two")
        self.assertEqual(runbox.open_question(self.run_dir)["n"], relay)
        self.assertEqual(runbox.open_question(self.run_dir)["kind"], "RELAY")
        # A request that answers nothing, or answers an item that asked nothing, leaves the question open.
        runbox.request(self.run_dir, "message", ["note.md"])
        runbox.request(self.run_dir, "message", ["note.md"], answers=say)
        self.assertEqual(runbox.open_question(self.run_dir)["n"], relay)
        runbox.request(self.run_dir, "reply-file", ["reply.md"], answers=relay)
        self.assertIsNone(runbox.open_question(self.run_dir))
        prompt = runbox.emit(self.run_dir, "PROMPT", "go on?")
        runbox.emit(self.run_dir, "SAY", "three")
        self.assertEqual(runbox.open_question(self.run_dir)["n"], prompt)
        landing = runbox.emit(self.run_dir, "LANDING")
        self.assertEqual(runbox.open_question(self.run_dir)["n"], landing)

    def test_a_taken_over_request_is_read_back_and_answers_its_question(self):
        # The driver writes it when a fallback takes a relay over: the boxes then say the relay is not open.
        relay = runbox.emit(self.run_dir, "RELAY", "relay-001.md")
        self.assertEqual(runbox.open_question(self.run_dir)["n"], relay)
        n = runbox.request(self.run_dir, "taken-over", session="driver", answers=relay)
        [item] = runbox.inbox_after(self.run_dir, 0)
        self.assertEqual((item["n"], item["kind"], item["args"], item["session"], item["answers"]),
                         (n, "taken-over", [], "driver", relay))
        self.assertIsNone(runbox.open_question(self.run_dir))
        self.assertEqual(runbox.answer_for(self.run_dir, relay)["kind"], "taken-over")

    def test_answer_for_returns_the_first_answer(self):
        relay = runbox.emit(self.run_dir, "RELAY")
        self.assertIsNone(runbox.answer_for(self.run_dir, relay))
        runbox.request(self.run_dir, "stop")
        runbox.request(self.run_dir, "reply-word", ["yes"], session="a", answers=relay)
        runbox.request(self.run_dir, "reply-word", ["no"], session="b", answers=relay)
        got = runbox.answer_for(str(self.run_dir), relay)
        self.assertEqual((got["n"], got["args"], got["session"]), (2, ["yes"], "a"))
        self.assertIsNone(runbox.answer_for(self.run_dir, relay + 1))


# Stands in for a driver: it takes the run's driver lock, says so, and holds it until its input closes or it dies.
HOLDER = """
import fcntl, sys
fh = open(sys.argv[1], "a+")
fcntl.flock(fh, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
"""


@contextlib.contextmanager
def a_look_under_way(look):
    """Run look(), a command's look at a lock (runbox.driver_pid, switch.lock_free), in another thread, and hold it
    at the moment it has the lock file in its grip, for the length of the block: so that a look made in the block
    comes in the middle of it, as two commands' looks at the same moment can."""
    real, held, go_on = fcntl.flock, threading.Event(), threading.Event()

    def flock(fh, op):
        real(fh, op)
        if threading.current_thread() is looker and op & fcntl.LOCK_NB:
            held.set()
            go_on.wait(10)

    looker = threading.Thread(target=look)
    with unittest.mock.patch("fcntl.flock", flock):
        looker.start()
        try:
            if not held.wait(10):
                raise AssertionError("the look never took the lock file")
            yield
        finally:
            go_on.set()
            looker.join(10)


def hold_driver_lock(test, run_dir):
    """A process holding <run_dir>/.driver.lock; it is gone when the test ends."""
    proc = subprocess.Popen([sys.executable, "-I", "-c", HOLDER, str(Path(run_dir) / ".driver.lock")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def end():
        proc.kill()
        proc.communicate()

    test.addCleanup(end)
    test.assertEqual(proc.stdout.readline(), "held\n")
    return proc


class DriverRecord(RunDir):
    def test_stop_reasons_are_the_seven_words_a_driver_stops_with(self):
        self.assertEqual(runbox.STOP_REASONS, ("needs-user", "done", "paused", "unattended", "limit", "error",
                                               "fatal"))

    def test_write_and_read_driver(self):
        self.assertIsNone(runbox.read_driver(self.run_dir))
        runbox.write_driver(str(self.run_dir), pid=12, state="running", v=9)
        self.assertEqual(runbox.read_driver(str(self.run_dir)), {"v": 1, "pid": 12, "state": "running"})
        runbox.write_driver(self.run_dir, state="stopped", reason="paused")  # the record is replaced, not merged
        self.assertEqual(runbox.read_driver(self.run_dir), {"v": 1, "state": "stopped", "reason": "paused"})
        for text in ('{"v": 1, "pi', "[1]", ""):
            with self.subTest(text=text):
                (self.run_dir / "driver.json").write_text(text, encoding="utf-8")
                self.assertIsNone(runbox.read_driver(self.run_dir))

    def test_driver_pid_needs_a_held_lock(self):
        runbox.write_driver(self.run_dir, pid=4321)
        lock = self.run_dir / ".driver.lock"
        self.assertIsNone(runbox.driver_pid(self.run_dir))
        self.assertFalse(lock.exists())  # looking does not create it
        lock.touch()
        self.assertIsNone(runbox.driver_pid(self.run_dir))
        holder = hold_driver_lock(self, self.run_dir)
        self.assertEqual(runbox.driver_pid(str(self.run_dir)), 4321)
        self.assertEqual(runbox.driver_pid(self.run_dir), 4321)  # looking does not take the lock away
        holder.kill()  # a driver killed at any moment: the kernel releases its lock, and its files stay
        holder.wait()
        self.assertIsNone(runbox.driver_pid(self.run_dir))
        self.assertTrue(lock.exists())

    def test_looks_at_the_same_moment_do_not_take_each_other_for_a_driver(self):
        # wait polls the lock twice a second, and status, start and the deck look at it too: a look that comes while
        # another is under way must still see that no driver holds the run.
        import switch
        runbox.write_driver(self.run_dir, pid=4321, state="running")
        lock = self.run_dir / ".driver.lock"
        lock.touch()
        with a_look_under_way(lambda: runbox.driver_pid(self.run_dir)):
            self.assertIsNone(runbox.driver_pid(self.run_dir))
            self.assertFalse(runbox.lock_held(lock))
            self.assertTrue(switch.lock_free(lock))
        hold_driver_lock(self, self.run_dir)  # and a driver that holds the run is still seen
        self.assertEqual(runbox.driver_pid(self.run_dir), 4321)
        self.assertTrue(runbox.lock_held(lock))
        self.assertFalse(switch.lock_free(lock))

    def test_driver_pid_is_none_when_the_record_names_no_process(self):
        hold_driver_lock(self, self.run_dir)
        self.assertIsNone(runbox.driver_pid(self.run_dir))
        for text in ('{"v": 1, "pi', '{"v": 1}', '{"v": 1, "pid": "12"}', '{"v": 1, "pid": 0}',
                     '{"v": 1, "pid": true}'):
            with self.subTest(text=text):
                (self.run_dir / "driver.json").write_text(text, encoding="utf-8")
                self.assertIsNone(runbox.driver_pid(self.run_dir))


# One session command that changes the listener many times, as wait (beat) and attach (generation) do at once.
LISTENER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import runbox
start = Path(sys.argv[3])
while not start.exists():
    time.sleep(0.001)
for _ in range(50):
    if sys.argv[4] == "bump":
        runbox.bump_generation(sys.argv[2])
    else:
        runbox.beat(sys.argv[2])
"""


class Listener(RunDir):
    def test_listener_generation_and_beat(self):
        self.assertEqual(runbox.read_listener(self.run_dir), {"gen": 0, "beat": 0.0})
        self.assertEqual(runbox.bump_generation(str(self.run_dir), now=100.0), 1)
        self.assertEqual(runbox.read_listener(self.run_dir), {"gen": 1, "beat": 100.0})
        self.assertEqual(runbox.bump_generation(self.run_dir, now=200.0), 2)
        self.assertEqual(runbox.read_listener(str(self.run_dir)), {"gen": 2, "beat": 200.0})
        self.assertIsNone(runbox.beat(str(self.run_dir), now=250.5))
        self.assertEqual(runbox.read_listener(self.run_dir), {"gen": 2, "beat": 250.5})

    def test_beat_and_bump_default_to_the_time_now(self):
        for change in (runbox.beat, runbox.bump_generation):
            with self.subTest(change=change.__name__):
                before = time.time()
                change(self.run_dir)
                self.assertTrue(before <= runbox.read_listener(self.run_dir)["beat"] <= time.time())

    def test_an_unreadable_listener_reads_as_zeros(self):
        for text in ('{"gen": 3, "be', "[3]", '{"gen": 3}', '{"gen": "x", "beat": 1}', '{"gen": 3, "beat": null}'):
            with self.subTest(text=text):
                (self.run_dir / ".listener").write_text(text, encoding="utf-8")
                self.assertEqual(runbox.read_listener(self.run_dir), {"gen": 0, "beat": 0.0})

    def test_a_beat_never_takes_back_a_generation_raised_at_the_same_moment(self):
        start = self.run_dir.parent / "start"
        procs = [subprocess.Popen([sys.executable, "-I", "-c", LISTENER, str(SCRIPTS), str(self.run_dir), str(start),
                                   what], stderr=subprocess.PIPE, text=True) for what in ["bump", "beat"] * 4]
        start.touch()
        for proc in procs:
            err = proc.communicate(timeout=60)[1]
            self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(runbox.read_listener(self.run_dir)["gen"], 200)


class OutboxPosition(RunDir):
    def test_outbox_pos_round_trip(self):
        self.assertEqual(runbox.outbox_pos(self.run_dir), 0)
        runbox.set_outbox_pos(str(self.run_dir), 7)
        self.assertEqual(runbox.outbox_pos(str(self.run_dir)), 7)
        runbox.set_outbox_pos(self.run_dir, 12)
        self.assertEqual(runbox.outbox_pos(self.run_dir), 12)


if __name__ == "__main__":
    unittest.main()
