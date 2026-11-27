"""Tests for scripts/kinds.py, the table of worker kinds: the cost report built from it, and its templates.

Usage:
  python3 -I -m unittest discover -s tests -p "test_kinds.py"
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))  # -I drops the script's own folder from sys.path

import costs  # noqa: E402
import kinds  # noqa: E402
import test_golden  # noqa: E402

TEMPLATES = ROOT / "references" / "templates"


class CostRoles(unittest.TestCase):
    def test_roles_are_built_from_the_kinds(self):
        self.assertEqual(costs.ROLES, [(k.tag, k.cost_role) for k in kinds.KINDS])
        for k in kinds.KINDS:
            with self.subTest(kind=k.name):
                self.assertNotEqual(k.cost_role, "Other")  # the report's row for a tag that no kind matches

    def test_cost_report_of_the_sample_log_is_unchanged(self):
        golden = (test_golden.GOLDEN / "costs.md").read_text(encoding="utf-8")
        self.assertEqual(costs.summarize(test_golden.SAMPLE), golden)
        # A run's finish step runs the script itself with -I, which leaves the script's folder off sys.path. The tests
        # add that folder themselves, so only a real run shows that costs.py still finds the modules next to it.
        with tempfile.TemporaryDirectory(prefix="run folder ") as run_dir:  # a path with a space in it
            state = Path(run_dir) / "state.json"
            state.write_text(json.dumps({"RUN_DIR": run_dir}), encoding="utf-8")
            shutil.copy(test_golden.SAMPLE, Path(run_dir) / "progress.log")
            ran = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "costs.py"), "--state", str(state)],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual((ran.returncode, ran.stdout), (0, golden), ran.stderr)

    def test_every_tag_in_the_sample_log_matches_exactly_one_kind_first(self):
        tags = {m["tag"] for m in map(costs.LINE.search, test_golden.sample_lines()) if m}
        self.assertTrue(tags)
        for tag in sorted(tags):
            with self.subTest(tag=tag):
                self.assertNotEqual(costs.role(tag), "Other")
                matched = [k.name for k in kinds.KINDS if re.search(k.tag, tag)]
                self.assertEqual(len(matched), 1, matched)


class Templates(unittest.TestCase):
    def test_every_template_is_a_kinds_template_or_a_fragment(self):
        unwritten = {"handoff.txt"}  # listed as a fragment before the file exists
        found = {p.name for p in TEMPLATES.iterdir()} - unwritten
        listed = {name for k in kinds.KINDS for name in k.templates} | set(kinds.FRAGMENTS)
        self.assertEqual(found, listed - unwritten)

    def test_every_kinds_template_exists(self):
        for k in kinds.KINDS:
            with self.subTest(kind=k.name):
                # A design review has four templates, none the main one. A resumed worker has no template at all.
                if k.name in ("design-review", "resumed"):
                    self.assertIsNone(k.template)
                else:
                    self.assertEqual(k.templates[:1], (k.template,))
                self.assertEqual(not k.templates, k.name == "resumed")
                for name in k.templates:
                    self.assertTrue((TEMPLATES / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
