"""Tests for Adapter.usage_limit: which messages are a usage limit, and when the limit resets."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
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
        for text in ("read 429 lines of quota.py", "the rate of change", "",
                     "connection reset after 30s idle", "request failed, retry in 2s", "resets 3:30pm",
                     '"retryDelay": "12s"', "resets Nov 30 at 9am", "reset after 45s"):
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
    ("You've hit your limit · resets 3:30pm", None, 9000),
    ("You've hit your limit · resets 1pm", None, 86400),
    ("hit your limit · resets 2am (Not/AZone)", None, None),
    ("hit your limit · resets 2am (Nowhere)", None, None),
    ("hit your limit · resets Nov 30, 9am", None, 2 * 86400 + 20 * 3600),
    ("hit your limit · resets Nov 30 at 9am", None, 2 * 86400 + 20 * 3600),
    ("hit your limit · resets Dec 9 at 9am", None, None),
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
    # A warning is not a limit: the overload keeps its own delay, and a five-hour rejection beats a weekly warning.
    ("API Error: 529 overloaded_error", {"status": "allowed", "unifiedWindows": {
        "seven_day": {"status": "allowed_warning", "resetsAt": NOW + 400000}}}, 300),
    ("You've hit your limit", {"status": "allowed", "unifiedWindows": {
        "five_hour": {"status": "rejected", "resetsAt": NOW + 100},
        "seven_day": {"status": "allowed_warning", "resetsAt": NOW + 400000}}}, 100),
    # The edges of the allowed range.
    ("You've hit your limit", {"status": "rejected", "resetsAt": NOW}, None),
    ("You've hit your limit", {"status": "rejected", "resetsAt": NOW + 691200}, 691200),
    ("You've hit your limit", {"status": "rejected", "resetsAt": NOW + 691201}, None),
    ("You've hit your limit · resets 2am (overloaded_error)", None, 46800),
    ("You've hit your limit · resets tomorrow", None, None),
    ("You've hit your limit · resets 13pm", None, None),
    # A reset time that cannot be used (stale, or a form that does not read) gives way to the next one found.
    ("You've hit your limit · resets 3:30pm", {"status": "rejected", "resetsAt": NOW - 5}, 9000),
    ("You've hit your limit · resets 3:30pm", {"status": "rejected", "resetsAt": NOW + 700000}, 9000),
    ("hit your limit · resets 13pm\n resets 3:30pm", None, 9000),
    ("hit your limit · resets Feb 30 at 9am; resets 3:30pm", None, 9000),
    ("You've hit your limit · resets 13pm (overloaded_error)", None, 300),
    ("API Error: 529 Overloaded_Error", None, 300),
]

AGY_TABLE = [
    ("RESOURCE_EXHAUSTED: quota will reset after 2h30m5s", None, 9005),
    ("usage limit: resets after 45s", None, 45),
    ("RESOURCE_EXHAUSTED: Please retry in 34.07s", None, 34.07),
    ('RESOURCE_EXHAUSTED {"retryDelay": "12s"}', None, 12),
    ("usageLimitReached: You've hit your 5-hour limit", None, None),
    ("usage limit: reset after 300h", None, None),
    ("usage limit: quota will reset after 1h 30m", None, 5400),
    # An overloaded service is retried after the overload delay, unless the message names a delay of its own.
    ("RESOURCE_EXHAUSTED: 503 overloaded_error", None, 300),
    ("overloaded_error: Please retry in 12s", None, 12),
    # A "reset after" with no delay in it (a connection reset) does not hide a later one that has a delay.
    ("connection reset after error\nRESOURCE_EXHAUSTED: quota resets after 2h30m5s", None, 9005),
    ("RESOURCE_EXHAUSTED: 503 OVERLOADED_ERROR", None, 300),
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
                    self.assertIsNotNone(got.resets_at)
                    self.assertAlmostEqual(got.resets_at - NOW, offset, places=3)

    def test_claude_reset_times(self):
        self.check("claude", CLAUDE_TABLE)

    def test_claude_overload_retry_is_the_callers_number(self):
        got = harnesses.ADAPTERS["claude"].usage_limit("API Error: 529 overloaded_error", NOW, overload_retry=7)
        self.assertEqual(got.resets_at - NOW, 7)

    @unittest.skipIf(BERLIN is None, "Europe/Berlin cannot be loaded here")
    def test_claude_reset_time_in_a_named_zone(self):
        got = harnesses.ADAPTERS["claude"].usage_limit("hit your limit · resets 2am (Europe/Berlin)", NOW)
        self.assertAlmostEqual(got.resets_at, berlin_next_2am(), places=3)

    @unittest.skipIf(BERLIN is None, "zone database cannot be loaded here")
    def test_claude_reset_time_in_a_zone_without_a_slash(self):
        got = harnesses.ADAPTERS["claude"].usage_limit("hit your limit · resets 2am (UTC)", NOW)
        utc = datetime.fromtimestamp(NOW, timezone.utc)
        want = utc.replace(hour=2, minute=0, second=0, microsecond=0)
        if want.timestamp() <= NOW:
            want += timedelta(days=1)
        self.assertAlmostEqual(got.resets_at, want.timestamp(), places=3)

    @unittest.skipIf(BERLIN is None, "Europe/Berlin cannot be loaded here")
    def test_claude_reset_time_in_the_hour_that_repeats_when_the_clocks_go_back(self):
        # 2026-10-25 in Berlin: 02:00-03:00 runs twice, first in summer time (CEST), then in winter time (CET).
        # At 02:50 CEST, "resets 2:15am" is 02:15 CET, 25 minutes away, not 02:15 the next day.
        cls = harnesses.ADAPTERS["claude"]
        for now, text, minutes in (
                (datetime(2026, 10, 25, 2, 50, tzinfo=BERLIN, fold=0), "resets 2:15am", 25),
                (datetime(2026, 10, 25, 2, 50, tzinfo=BERLIN, fold=0), "resets Oct 25 at 2:15am", 25),
                (datetime(2026, 10, 25, 2, 15, tzinfo=BERLIN, fold=0), "resets 2:45am", 30),
                (datetime(2026, 10, 25, 2, 15, tzinfo=BERLIN, fold=1), "resets 2:45am", 30),
                (datetime(2026, 10, 25, 2, 50, tzinfo=BERLIN, fold=1), "resets 2:15am", 23 * 60 + 25)):
            with self.subTest(now=now.isoformat(), fold=now.fold, text=text):
                got = cls.usage_limit(f"hit your limit · {text} (Europe/Berlin)", now.timestamp())
                self.assertAlmostEqual((got.resets_at - now.timestamp()) / 60, minutes, places=3)

    def test_claude_stream_keeps_the_latest_rate_limit_event(self):
        cls, acc = harnesses.ADAPTERS["claude"], {}
        for info in ({"status": "allowed"}, {"status": "rejected", "resetsAt": 5}):
            cls.parse_stream_event({"type": "rate_limit_event", "rate_limit_info": info}, acc)
        self.assertEqual(acc["rate_event"], {"status": "rejected", "resetsAt": 5})
        self.assertNotIn("active", acc)

    def test_antigravity_reset_times(self):
        self.check("antigravity", AGY_TABLE)

    def test_antigravity_overload_retry_is_the_callers_number(self):
        got = harnesses.ADAPTERS["antigravity"].usage_limit("RESOURCE_EXHAUSTED: 503 overloaded_error", NOW,
                                                            overload_retry=7)
        self.assertEqual(got.resets_at, NOW + 7)


if __name__ == "__main__":
    unittest.main()
