"""Golden tests: today's output for the recorded run animation/sample-progress.log, pinned so a change shows.

Usage:
  python3 -I -m unittest discover -s tests -p "test_golden.py"
  python3 -I tests/test_golden.py --write      regenerate the golden files from the code as it is

The golden files in tests/fixtures/golden/ are generated, never edited by hand. Exit 0 on success, 2 on bad usage.
"""
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))  # -I drops the script's own folder from sys.path
sys.path.insert(0, str(ROOT / "animation"))

import costs  # noqa: E402
import cues  # noqa: E402
import watch  # noqa: E402

SAMPLE = ROOT / "animation" / "sample-progress.log"
# The folder the sample run was recorded in (its first line names it). `wait` is given the real run folder, so the
# notes are formatted with it and the path shortening is pinned too.
RUN_DIR = Path("/home/dev/.local/state/mission-control/runs/PAY-142-20261124-0902")
GOLDEN = ROOT / "tests" / "fixtures" / "golden"


def sample_lines():
    return SAMPLE.read_text(encoding="utf-8").splitlines()


def cue_rows(lines):
    """One entry per line: None when the line gives no cue, else [kind, task, arg, ok, stamp]."""
    return [None if (c := cues.parse_line(line)) is None else list(c) for line in lines]


def note_rows(lines):
    """For each line `wait` shows: '1' or '0' for whether it wakes the Capsule Communicator, a tab, the note."""
    return [f"{1 if watch.wakes(line) else 0}\t" + watch.format_line(line, RUN_DIR)
            for line in lines if watch.shows(line)]


def write_golden():
    GOLDEN.mkdir(parents=True, exist_ok=True)
    (GOLDEN / "cues.json").write_text(json.dumps(cue_rows(sample_lines()), indent=1) + "\n", encoding="utf-8")
    (GOLDEN / "notes.txt").write_text("\n".join(note_rows(sample_lines())) + "\n", encoding="utf-8")
    (GOLDEN / "costs.md").write_text(costs.summarize(SAMPLE), encoding="utf-8")


class GoldenTests(unittest.TestCase):
    def test_sample_log_cues_match_golden(self):
        golden = json.loads((GOLDEN / "cues.json").read_text(encoding="utf-8"))
        self.assertEqual(cue_rows(sample_lines()), golden)

    def test_sample_log_notes_match_golden(self):
        golden = (GOLDEN / "notes.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(note_rows(sample_lines()), golden)

    def test_sample_log_costs_match_golden(self):
        self.assertEqual(costs.summarize(SAMPLE), (GOLDEN / "costs.md").read_text(encoding="utf-8"))

    def test_driver_lines_are_notes_and_not_cues(self):
        """The new [progress] lines a driver writes are shown by wait, and wake it; the animation shows nothing."""
        for line in ("12:00:00 [progress] hand-over: none -> x:1",
                     "12:00:00 [progress] driver stopped: no session has listened for 10 minutes",
                     "12:00:00 [progress] usage limit on claude:opus@high: waiting until 03:00, then retrying",
                     "12:00:00 [progress] usage limit on claude:opus@high: retrying",
                     "12:00:00 [progress] usage limit on antigravity:big@high: waiting until 03:00, then retrying",
                     "12:00:00 [progress] usage limit on antigravity:big@high: retrying"):
            with self.subTest(line=line):
                self.assertTrue(watch.shows(line))
                self.assertTrue(watch.wakes(line))
                self.assertIsNone(cues.parse_line(line))

    def test_notes_show_paths_relative_to_the_run_folder(self):
        notes = "\n".join(note_rows(sample_lines()))
        self.assertIn(str(RUN_DIR), "\n".join(sample_lines()))
        self.assertNotIn(f"{RUN_DIR}/", notes)

    def test_a_changed_pattern_is_caught(self):
        golden = (GOLDEN / "notes.txt").read_text(encoding="utf-8").splitlines()
        with mock.patch.object(watch, "ROUTINE", re.compile("never-matches")):
            self.assertNotEqual(note_rows(sample_lines()), golden)


if __name__ == "__main__":
    if sys.argv[1:] == ["--write"]:
        write_golden()
    elif len(sys.argv) > 1:
        sys.exit(2)
    else:
        unittest.main()
