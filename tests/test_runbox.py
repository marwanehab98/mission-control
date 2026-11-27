"""Tests for runbox.py: the settings and the run folder's records."""
import datetime
import json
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


if __name__ == "__main__":
    unittest.main()
