"""Tests for Adapter.usage_limit: which messages are a usage limit, and when the limit resets."""
import sys
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))
import harnesses  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
