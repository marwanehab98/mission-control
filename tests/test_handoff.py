"""Tests for the hand-over note a new Crew worker gets for an interrupted round (run_task.handoff_note).

Usage:
  python3 -I -m unittest discover -s tests -p "test_handoff.py"
"""
import json
import shutil
import sys
import unittest

from helpers import SKILL, Base, sh

sys.path.insert(0, str(SKILL / "scripts"))
import common  # noqa: E402
import run_task  # noqa: E402

TAG = "01-implement"
WHY = "the run stopped unexpectedly"


class HandoffNote(Base):
    def setUp(self):
        super().setUp()
        self.state.write_text(json.dumps({**self.st(), "BASE_SHA_01": self.base}), encoding="utf-8")

    def note(self, why=WHY, tag=TAG):
        return run_task.handoff_note(common.Run(self.state), "01", why, tag)

    def log_lines(self, *lines):
        with (self.run_dir / "progress.log").open("a", encoding="utf-8") as f:
            f.writelines(f"10:00:00 {line}\n" for line in lines)

    def commit(self, name):
        (self.impl / name).write_text(f"{name}\n", encoding="utf-8")
        sh("git", "-C", str(self.impl), "add", name)
        sh("git", "-C", str(self.impl), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", f"add {name}")

    @staticmethod
    def section(note, heading):
        """The lines under the heading that starts with this text, up to the next heading."""
        headings = ("Commits since", "Uncommitted changes", "What the previous worker")
        lines = note.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith(heading)) + 1
        found = []
        for line in lines[start:]:
            if line.startswith(headings):
                break
            found.append(line)
        return found

    def test_nothing_to_hand_over(self):
        self.assertIsNone(self.note())  # no progress.log at all
        # Lines that are no start of this round's worker: another round's, a longer tag, and a worker quoting one.
        self.log_lines("[worker] start 01-fix-1 (antigravity pid=1) log=/x",
                       "[worker] start 01-implement-2 (antigravity pid=1) log=/x",
                       f"[worker +3s] 02-implement: says: [worker] start {TAG} (antigravity pid=1)",
                       "[progress] 01 impl dispatched antigravity:g@high")
        self.assertIsNone(self.note())

    def test_a_started_worker_or_a_dirty_tree_is_something_to_hand_over(self):
        for tag in (TAG, f"{TAG}-resume"):
            with self.subTest(started=tag):
                (self.run_dir / "progress.log").write_text("", encoding="utf-8")
                self.log_lines(f"[worker] start {tag} (antigravity pid=1) log=/x")
                note = self.note()
                self.assertEqual(self.section(note, "Commits since"), ["none"])
                self.assertEqual(self.section(note, "Uncommitted changes"), ["none"])
        (self.run_dir / "progress.log").unlink()
        (self.impl / "half.txt").write_text("partial\n", encoding="utf-8")
        note = self.note()
        self.assertEqual(self.section(note, "Uncommitted changes"), ["?? half.txt"])
        self.assertEqual(self.section(note, "What the previous worker"), ["none"])

    def test_note_lists_commits_changes_and_last_lines(self):
        self.commit("one.txt")
        self.commit("two.txt")
        (self.impl / "a.txt").write_text("changed\n", encoding="utf-8")  # " M": the leading space must survive
        (self.impl / "new.txt").write_text("new\n", encoding="utf-8")
        self.log_lines(f"[worker] start {TAG} (antigravity pid=1) log=/x",
                       *[f"[worker +{n}s] {TAG}: step {n:02d}" for n in range(1, 18)],
                       f"[worker +18s] {TAG}-resume: step 18",
                       f"[worker +19s] {TAG}-2: another round",
                       "[worker +19s] 02-implement: another task",
                       f"[progress] 01 gate exit=0 /r/gates/{TAG}.log",
                       f"[worker +20s] {TAG}: step 20")
        note = self.note()
        self.assertEqual(note.splitlines()[:3],
                         ["Task 01: Task 01", f"The previous worker on this round stopped because {WHY}.",
                          f"Commits since the task began (git log --oneline {self.base}..HEAD, at most 30):"])
        commits = self.section(note, "Commits since")
        self.assertEqual([line.split(" ", 1)[1] for line in commits], ["add two.txt", "add one.txt"])
        self.assertEqual(self.section(note, "Uncommitted changes"), [" M a.txt", "?? new.txt"])
        seen = self.section(note, "What the previous worker")
        self.assertEqual([line.split(": ", 1)[1] for line in seen],
                         [f"step {n:02d}" for n in range(5, 18)] + ["step 18", "step 20"])

    def test_note_is_cut_to_4000_characters(self):
        self.log_lines(f"[worker] start {TAG} (antigravity pid=1) log=/x",
                       *[f"[worker +{n}s] {TAG}: says: {'x' * 600}" for n in range(15)])
        note = self.note()
        self.assertEqual(len(note), 4000)
        self.assertTrue(note.startswith("Task 01: Task 01\n"))

    def test_caps(self):
        for n in range(35):
            sh("git", "-C", str(self.impl), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", f"c{n}",
               "--allow-empty")
        for n in range(60):
            (self.impl / f"f{n:02d}").write_text("x\n", encoding="utf-8")
        note = self.note()
        self.assertEqual(len(self.section(note, "Commits since")), 30)
        self.assertEqual(len(self.section(note, "Uncommitted changes")), 50)

    def test_a_half_written_or_unreadable_progress_log_does_not_stop_the_note(self):
        log = self.run_dir / "progress.log"
        log.write_bytes(f"10:00:00 [worker] start {TAG} (antigravity pid=1)\n10:00:01 [worker +1s] {TAG}: sa"
                        .encode() + b"\xff\xfe")
        self.assertIn(f"[worker +1s] {TAG}: sa", self.note())
        log.unlink()
        log.mkdir()  # cannot be read at all
        (self.impl / "half.txt").write_text("partial\n", encoding="utf-8")
        self.assertEqual(self.section(self.note(), "What the previous worker"), ["none"])

    def test_a_run_folder_with_a_space(self):
        spaced = self.tmp / "a run"
        shutil.move(str(self.run_dir), str(spaced))
        self.run_dir, self.state = spaced, spaced / "state.json"
        self.state.write_text(json.dumps({**self.st(), "RUN_DIR": str(spaced)}), encoding="utf-8")
        self.log_lines(f"[worker] start {TAG} (antigravity pid=1) log={spaced}/logs/{TAG}-1.log")
        self.assertIn(f"log={spaced}/logs/{TAG}-1.log", self.note())


if __name__ == "__main__":
    unittest.main()
