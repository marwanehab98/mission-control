"""Tests for Adapter.usage_limit: which messages are a usage limit, and when the limit resets."""
import sys
import unittest
from datetime import datetime
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))
import harnesses  # noqa: E402

try:
    from zoneinfo import ZoneInfo
    BERLIN = ZoneInfo("Europe/Berlin")
except Exception:  # the zone database may be missing on this machine
    BERLIN = None

FIXTURES = SKILL / "tests" / "fixtures" / "harness"


def messages(name):
    return [ln for ln in (FIXTURES / name).read_text().splitlines() if ln.strip()]


class Detection(unittest.TestCase):
    def test_every_message_detected_today_is_detected_by_both_adapters(self):
        for fixture in ("claude_usage_messages.txt", "agy_usage_messages.txt"):
            for line in messages(fixture):
                for name, cls in harnesses.ADAPTERS.items():
                    with self.subTest(adapter=name, line=line):
                        got = cls.usage_limit(line, 1000.0)
                        self.assertIsNotNone(got)
                        self.assertEqual(got.line, line)

    def test_ordinary_text_is_not_a_limit(self):
        for text in ("read 429 lines of quota.py", "the rate of change", ""):
            for name, cls in harnesses.ADAPTERS.items():
                with self.subTest(adapter=name, text=text):
                    self.assertIsNone(cls.usage_limit(text, 1000.0))


NOW = datetime(2026, 11, 27, 13, 0).timestamp()


def berlin_next_2am():
    """The next 02:00 in Berlin after NOW, computed independently of the adapter."""
    local = datetime.fromtimestamp(NOW, BERLIN)
    day = local.replace(hour=2, minute=0, second=0, microsecond=0)
    if day.timestamp() <= NOW:
        day = datetime.fromtimestamp(day.timestamp() + 86400, BERLIN).replace(hour=2)
    return day.timestamp()


CLAUDE_TABLE = [
    ("You've hit your limit · resets 2am", None, 46800),
    ("resets 3:30pm", None, 9000),
    ("resets 1pm", None, 86400),
    ("resets 2am (Not/AZone)", None, None),
    ("resets Nov 30, 9am", None, 2 * 86400 + 20 * 3600),
    ("resets Nov 30 at 9am", None, 2 * 86400 + 20 * 3600),
    ("resets Dec 9 at 9am", None, None),
    ("You've hit your limit", {"status": "rejected", "resetsAt": NOW + 600}, 600),
    ("You've hit your limit · resets 2am", {"status": "rejected", "resetsAt": NOW + 600}, 600),
    ("You've hit your limit · resets 2am", {"status": "allowed", "resetsAt": NOW + 600,
                                             "unifiedWindows": {"five_hour": {"status": "allowed",
                                                                              "resetsAt": NOW + 5}}}, 46800),
    ("You've hit your limit", {"status": "allowed", "unifiedWindows": {
        "five_hour": {"status": "rejected", "resetsAt": NOW + 100},
        "seven_day": {"status": "rejected", "resetsAt": NOW + 900}}}, 900),
    ("You've hit your limit", {"status": "rejected", "resetsAt": NOW - 5}, None),
    ("You've hit your limit", {"status": "rejected", "resetsAt": NOW + 700000}, None),
    ("API Error: 529 overloaded_error", None, 300),
    ("You've hit your limit · resets 2am (overloaded_error)", None, 46800),
    ("You've hit your limit · resets tomorrow", None, None),
]

AGY_TABLE = [
    ("quota will reset after 2h30m5s", None, 9005),
    ("resets after 45s", None, 45),
    ("Please retry in 34.07s", None, 34.07),
    ('"retryDelay": "12s"', None, 12),
    ("usageLimitReached: You've hit your 5-hour limit", None, None),
    ("reset after 300h", None, None),
    ("quota will reset after 1h 30m", None, 5400),
]


class ResetTimes(unittest.TestCase):
    def check(self, name, table):
        cls = harnesses.ADAPTERS[name]
        for text, event, offset in table:
            with self.subTest(text=text, event=event):
                got = cls.usage_limit(text, NOW, rate_event=event)
                self.assertIsNotNone(got)
                if offset is None:
                    self.assertIsNone(got.resets_at)
                else:
                    self.assertAlmostEqual(got.resets_at - NOW, offset, places=3)

    def test_claude_reset_times(self):
        self.check("claude", CLAUDE_TABLE)

    def test_claude_overload_retry_is_the_callers_number(self):
        got = harnesses.ADAPTERS["claude"].usage_limit("API Error: 529 overloaded_error", NOW, overload_retry=7)
        self.assertEqual(got.resets_at - NOW, 7)

    @unittest.skipIf(BERLIN is None, "Europe/Berlin cannot be loaded here")
    def test_claude_reset_time_in_a_named_zone(self):
        got = harnesses.ADAPTERS["claude"].usage_limit("resets 2am (Europe/Berlin)", NOW)
        self.assertAlmostEqual(got.resets_at, berlin_next_2am(), places=3)

    def test_antigravity_reset_times(self):
        self.check("antigravity", AGY_TABLE)


if __name__ == "__main__":
    unittest.main()
