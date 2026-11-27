"""Tests for runbox.py: the settings and the run folder's records."""
import shutil
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
