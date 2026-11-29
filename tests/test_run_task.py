"""Tests for scripts/run_task.py against fake_agy.py. Run: bash tests/run_all.sh"""
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

from helpers import SKILL, Base, sh

sys.path.insert(0, str(SKILL / "scripts"))
import common  # noqa: E402
import harnesses  # noqa: E402
import run_task  # noqa: E402


class HappyPath(Base):
    def test_two_tasks_merge_in_order(self):
        (self.run_dir / "queue.txt").write_text("01 02\n")
        self.behave("commit", "pass", "pass", "commit", "pass", "pass")
        _, lines = self.expect(0, "QUEUE_EMPTY")
        merged = [l for l in lines if l.startswith("MERGED ")]
        self.assertEqual(len(merged), 2, lines)
        self.assertTrue(merged[0].startswith("MERGED 01 "))
        self.assertTrue(merged[1].startswith("MERGED 02 "))
        self.assertEqual(self.feature(), self.impl_head())
        self.assertEqual(sh("git", "-C", str(self.main), "branch", "--show-current"), "main")
        self.assertEqual((self.run_dir / "queue.txt").read_text().split(), [])
        calls = self.calls()
        impl = [c for c in calls if c["model"] == "g-high"]
        self.assertEqual(len(impl), 2)
        reviews = [c for c in calls if c["model"] == "small-high"]
        self.assertEqual(len(reviews), 4)
        self.assertIsNone(self.st("WAITING_ON"))
        self.assertIsNone(self.st("IMPL_CONVERSATION_ID_01"))
        self.assertIsNone(self.st("IMPL_CONVERSATION_ID_02"))


class GateAndFixes(Base):
    def test_stage2_counter_survives_gate_pass(self):
        # impl, s1 PASS, s2 FIX, fix fails gate, fix passes gate, s2 FIX, fix, s2 FIX -> escalate
        self.behave("commit", "pass", "fix", "commit-broken", "unbreak", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        self.assertEqual(self.st("STAGE_FIX_ROUNDS_01_S2"), "2")
        self.assertEqual(len(self.calls()), 8)

    def test_total_fix_cap_escalates(self):
        # s1 FIX(t1), gate fail(t2), gate pass, s1 PASS, s2 FIX(t3), gate fail(t4), gate pass, s2 FIX -> cap
        self.behave("commit", "fix", "commit-broken", "unbreak", "pass", "fix", "commit-broken", "unbreak", "fix")
        self.expect(20, "ESCALATE")
        self.assertEqual(self.st("TOTAL_FIX_ROUNDS_01"), "4")
        self.assertEqual(self.st("STAGE_FIX_ROUNDS_01_S2"), "1")

    def test_gate_failure_reuses_same_conversation_then_merges(self):
        self.behave("commit-broken", "unbreak", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        calls = self.calls()
        self.assertEqual(calls[0]["conversation"], "")
        self.assertEqual(calls[1]["conversation"], "conv_1")  # fix round resumed same conversation
        self.assertTrue(list((self.run_dir / "gates").glob("01-*.log")))
        self.assertEqual(self.st("GATE_FIX_ROUNDS_01"), "0")
        self.assertEqual(self.st("LOOP_01"), "merged")

    def test_fix_falls_back_to_fresh_worker_when_conversation_expired(self):
        self.behave({"do": "commit", "conv_id": "conv_impl_1"}, "fix", "commit", "pass", "pass")
        w = json.loads(self.world.read_text())
        w["expired_conversations"] = ["conv_impl_1"]
        self.world.write_text(json.dumps(w))
        self.expect(0, "QUEUE_EMPTY")
        calls = self.calls()
        # Call 0: impl (conv_impl_1), Call 1: s1 fix, Call 2: fix resume attempt (fails), Call 3: fresh fix, Call 4: s1 pass, Call 5: s2 pass
        self.assertEqual(calls[2]["conversation"], "conv_impl_1")
        self.assertEqual(calls[3]["conversation"], "")

    def crew_events(self):
        """Task 01's dispatch lines and every worker start, in progress.log order (stamps dropped)."""
        events = []
        for line in (self.run_dir / "progress.log").read_text().splitlines():
            text = line.split(" ", 1)[1]
            if text.startswith("[worker] start"):
                events.append("worker start")
            elif text.startswith("[progress] 01 ") and any(w in text for w in (" dispatched", " reused", " resume ")):
                events.append(text[len("[progress] "):])
        return events

    def test_crew_dispatch_is_logged_before_its_worker_starts(self):
        self.behave({"do": "commit", "conv_id": "conv_impl_1"}, "fix", "commit", "pass", "pass")
        w = json.loads(self.world.read_text())
        w["expired_conversations"] = ["conv_impl_1"]
        self.world.write_text(json.dumps(w))
        self.expect(0, "QUEUE_EMPTY")
        pair, review = "antigravity:g@high", "antigravity:small@high"
        self.assertEqual(self.crew_events(), [
            f"01 impl dispatched {pair}", "worker start",
            f"01 stage1 reviewer dispatched {review}", "worker start",
            f"01 fix reused {pair}", "worker start",  # the resume attempt, which fails
            f"01 fix resume failed; a fresh worker is dispatched {pair}", "worker start",
            f"01 stage1 reviewer dispatched {review}", "worker start",
            f"01 stage2 reviewer dispatched {review}", "worker start"])

    def test_fix_silent_new_conversation_cleans_stray_edits_before_fallback(self):
        stray = self.impl / "stray_fix.txt"
        self.behave(
            {"do": "commit", "conv_id": "conv_impl_1"},
            "fix",
            {"do": "response", "conv_id": "conv_fresh", "text": "contextless\n", "edit": str(stray)},
            "commit",
            "pass",
            "pass",
        )
        self.expect(0, "QUEUE_EMPTY")
        self.assertFalse(stray.exists())
        calls = self.calls()
        self.assertEqual(calls[2]["conversation"], "conv_impl_1")
        self.assertEqual(calls[3]["conversation"], "")
        changed = sh("git", "-C", str(self.impl), "show", "--stat", "--format=", self.st("LAST_MERGED"))
        self.assertNotIn("stray_fix.txt", changed)

    def test_two_fix_rounds_then_escalate_then_next_rung(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        last, _ = self.expect(20, "ESCALATE")
        self.assertIn("task 01, tier standard, attempt 1, next rung antigravity:g@xhigh, replan allowed", last)
        hist = (self.run_dir / "verdicts" / "01-history.md").read_text()
        self.assertIn(f"task=01 base={self.base}", hist)
        self.assertEqual(hist.count("VERDICT: FIX"), 3)
        self.expect(20, "ESCALATE")
        note = self.tmp / "note.md"
        note.write_text("steps 1-2 done\n")
        self.behave("commit", "pass", "pass")
        _, lines = self.expect(0, "QUEUE_EMPTY", "--director-result",
                               self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:g@xhigh"))
        self.assertTrue(lines[0].startswith("MERGED 01 "))
        impl_calls = [c for c in self.calls() if c["model"] == "g-xhigh"]
        self.assertEqual(len(impl_calls), 1)
        spec = Path(self.st("IMPLEMENT_SPEC_01")).read_text()
        self.assertIn("steps 1-2 done", spec)
        self.assertEqual(self.st("LOOP_01"), "merged")

    def test_result_line_with_trailing_prose_is_accepted(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        note = self.tmp / "note.md"
        note.write_text("steps 1-2 done\n")
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result", self.result_file(
            f"`RESULT: ESCALATE {self.base} {note} antigravity:g@xhigh.` The next rung should manage; see the note.\nMore."))
        self.assertEqual(self.st("PAIR_01"), "antigravity:g@xhigh")

    def test_verdict_falls_back_to_the_settle_message(self):
        self.behave("commit", "pass-body-only", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertIn("VERDICT: PASS", (self.run_dir / "verdicts" / "01-s1-1.md").read_text())

    def test_prose_settle_message_uses_the_review_file(self):
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(self.st("NO_VERDICT_01_S1"), "0")
        self.assertTrue(list((self.run_dir / "results").glob("01-s1-settle-*.md")))

    def test_no_verdict_twice_counts_as_fix(self):
        self.behave("commit", "noverdict", "noverdict", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(self.st("TOTAL_FIX_ROUNDS_01"), "1")

    def test_stage2_fix_rechecks_then_returns_to_stage2(self):
        self.behave("commit", "pass", "fix", "commit", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertTrue(list((self.run_dir / "gates").glob("01-2.log")))
        self.assertEqual(len([c for c in self.calls() if c["model"] == "small-high"]), 3)

    def test_a_fix_round_after_a_review_that_commits_nothing_escalates(self):
        self.behave("commit", "pass", "fix", "nocommit")
        self.expect(20, "ESCALATE")
        self.assertEqual(len(self.calls()), 4)  # no second gate run, no second stage 2 review
        self.assertEqual(len(list((self.run_dir / "gates").glob("01-*.log"))), 1)
        self.assertIn("the fix round after the stage 2 review's VERDICT: FIX made no commits",
                      (self.run_dir / "verdicts" / "01-history.md").read_text())

    def test_a_fix_round_after_a_gate_failure_that_commits_nothing_reruns_the_gate(self):
        # A flaky check may pass on the same commit: the gate reruns (here it fails again: two gate rounds).
        self.behave("commit-broken", "nocommit", "nocommit")
        self.expect(20, "ESCALATE")
        self.assertEqual(len(list((self.run_dir / "gates").glob("01-*.log"))), 3)
        self.assertNotIn("made no commits", (self.run_dir / "verdicts" / "01-history.md").read_text())

    def test_a_review_after_a_fix_round_is_a_re_review(self):
        self.behave("commit", "fix", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        specs = self.run_dir / "specs"
        first, second = (specs / "01-s1-1.txt").read_text(), (specs / "01-s1-2.txt").read_text()
        self.assertNotIn("re-review", first)
        self.assertNotIn("{{", first)
        calls = self.calls()
        reviewed, fixed = calls[1], calls[2]
        head1 = sh("git", "-C", str(self.impl), "rev-parse", "HEAD~1")
        head2 = sh("git", "-C", str(self.impl), "rev-parse", "HEAD")
        self.assertIn("This is a re-review.", second)
        self.assertIn(f"The fix range is {head1}..{head2}.", second)
        self.assertIn("Review notes.\nVERDICT: FIX", second)  # the previous verdict file, in full
        self.assertIn(f"Review range: {self.base}..{head2}.", second)  # the whole range still applies
        self.assertIn("every missing or extra item the previous review raised", second)
        self.assertNotIn("re-review", (specs / "01-s2-1.txt").read_text())  # stage 2 had no fix round
        self.assertIsNone(self.st("PREV_VERDICT_01_S1"))  # cleared when the stage passed
        self.assertTrue(reviewed and fixed)

    def test_a_re_review_takes_a_previous_verdict_larger_than_one_argument(self):
        self.behave("commit", "fix", "usage")  # the fix round hits a usage limit, so the verdict can be swapped
        self.expect(30, "PROMPT")
        big = ("Critical: a long finding.\n" * 12000) + "VERDICT: FIX\n"  # about 300 KB
        self.assertGreater(len(big), 300_000)
        Path(self.st("PREV_VERDICT_01_S1")).write_text(big)
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")
        second = (self.run_dir / "specs" / "01-s1-2.txt").read_text()
        self.assertIn(big.rstrip("\n"), second)
        self.assertIn("needs context.\nThis is a re-review.", second)
        self.assertIn("needs context.\nCheck that every requirement",
                      (self.run_dir / "specs" / "01-s1-1.txt").read_text())

    def test_a_stage2_re_review_names_its_findings_by_severity(self):
        self.behave("commit", "pass", "fix", "commit", "pass")
        self.expect(0, "QUEUE_EMPTY")
        second = (self.run_dir / "specs" / "01-s2-2.txt").read_text()
        self.assertIn("every Critical or Important finding the previous review raised", second)
        self.assertIn("as Minor.", second)

    def test_first_reviews_share_one_empty_re_review_file(self):
        self.behave("commit", "fix", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        specs = self.run_dir / "specs"
        self.assertEqual(sorted(f.name for f in specs.glob("*re-review*")), ["01-s1-2-re-review.txt", "no-re-review.txt"])
        self.assertEqual((specs / "no-re-review.txt").read_text(), "")

    def test_history_shows_a_passing_check_log_as_one_line(self):
        (self.docs / "flight-manifest.txt").write_text(
            "FEATURE_BRANCH=feature\nVERIFY_1=test ! -e BROKEN\nVERIFY_2=seq 1 5000; echo SUITE-OUTPUT\n")
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        hist = (self.run_dir / "verdicts" / "01-history.md").read_text()
        for n in (1, 2, 3):
            self.assertIn(f"\n=== 01-{n}.log: every check passed\n", hist)
        self.assertNotIn("SUITE-OUTPUT", hist)
        self.assertEqual(hist.count("VERDICT: FIX"), 3)  # the verdicts stay in full

    def test_history_shows_a_failing_check_log_as_its_failed_checks_and_their_tails(self):
        (self.docs / "flight-manifest.txt").write_text(
            "FEATURE_BRANCH=feature\n"
            "VERIFY_1=test ! -e BROKEN || { seq 1 3000; echo BROKEN-EXISTS; exit 1; }\n"
            "VERIFY_2=seq 1 5000; echo SUITE-OUTPUT\n")
        self.behave("commit-broken", "nocommit", "nocommit")
        self.expect(20, "ESCALATE")
        hist = (self.run_dir / "verdicts" / "01-history.md").read_text()
        log = self.run_dir / "gates" / "01-1.log"
        self.assertIn(f"\n=== 01-1.log: FAILED VERIFY_1 (full log: {log})\n--- VERIFY_1, last lines:\n", hist)
        self.assertIn("2999\n3000\nBROKEN-EXISTS\n", hist)  # the tail of the failed check's output
        self.assertNotIn("\n2900\n", hist)  # bounded: 80 lines
        self.assertNotIn("SUITE-OUTPUT", hist)  # the passing check's output is left out
        self.assertLess(len(hist), 3 * 8000 + 5000)

    def test_a_check_log_cut_off_mid_check_counts_as_failed(self):
        log = self.tmp / "01-1.log"
        log.write_text("worktree=x head=y\n\n=== GATE_1: make\nok\n\n=== GATE_1 exit=0\n\n=== GATE_2: pytest\nrunning\n")
        self.assertIn("FAILED GATE_2 (full log:", run_task.gate_summary(log))
        self.assertIn("--- GATE_2, last lines:\nrunning\n", run_task.gate_summary(log))
        log.write_text("worktree=x head=y\n\n=== GATE_1: make\n\n=== GATE_1 timed out after 5s\n")
        self.assertIn("FAILED GATE_1", run_task.gate_summary(log))

    def test_an_all_skipped_check_log_is_reported_as_skipped_not_failed(self):
        log = self.tmp / "01-1.log"
        log.write_text("worktree=x head=y\n\n=== GATE_1 skipped (BASELINE_SKIP): pytest\n\n"
                       "=== VERIFY_api_1 skipped (BASELINE_SKIP): npm test\n")
        self.assertEqual(run_task.gate_summary(log), "\n=== 01-1.log: every check skipped (GATE_1 VERIFY_api_1)\n")
        log.write_text("worktree=x head=y\n")
        self.assertIn("FAILED (no check ran) (full log:", run_task.gate_summary(log))

    def test_a_passing_check_log_with_skipped_checks_names_them(self):
        log = self.tmp / "01-1.log"
        log.write_text("worktree=x head=y\n\n=== GATE_1 skipped (BASELINE_SKIP): pytest\n\n"
                       "=== GATE_2: make\nok\n\n=== GATE_2 exit=0\n\n"
                       "=== GATE_repos_shop_api_1 skipped (BASELINE_SKIP): npm test\n")
        self.assertEqual(run_task.gate_summary(log),
                         "\n=== 01-1.log: every check that ran passed (2 skipped: GATE_1 GATE_repos_shop_api_1)\n")
        log.write_text("worktree=x head=y\n\n=== GATE_1: make\nok\n\n=== GATE_1 exit=0\n")
        self.assertEqual(run_task.gate_summary(log), "\n=== 01-1.log: every check passed\n")

    def test_a_failing_check_log_names_its_skipped_checks_after_the_failed_ones(self):
        log = self.tmp / "01-1.log"
        log.write_text("worktree=x head=y\n\n=== GATE_1 skipped (BASELINE_SKIP): pytest\n\n"
                       "=== GATE_2: make\nboom\n\n=== GATE_2 exit=2\n\n"
                       "=== GATE_repos_shop_api_1 skipped (BASELINE_SKIP): npm test\n")
        summary = run_task.gate_summary(log)
        self.assertTrue(summary.startswith(
            f"\n=== 01-1.log: FAILED GATE_2; skipped GATE_1 GATE_repos_shop_api_1 (full log: {log})\n"), summary)
        self.assertIn("--- GATE_2, last lines:\nboom\n", summary)

    def test_worker_prompts_let_a_task_rule_tests_out(self):
        self.behave("commit", "fix", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        specs = self.run_dir / "specs"
        rule = "When the task or {} design decisions rule tests out (no test runner, tests out of scope), "
        impl = (specs / "01-implement.txt").read_text()
        self.assertIn(rule.format("its") + "that overrides this: follow the task's own verification steps instead, "
                      "write no tests, and never build a scratch test harness or check script", impl)
        self.assertIn(rule.format("its") + "that holds in this round too", (specs / "01-fix-1.txt").read_text())
        self.assertIn(rule.format("the") + "that overrides this: do not raise missing tests as an item.",
                      (specs / "01-s1-1.txt").read_text())
        self.assertIn(rule.format("the") + "that overrides this: do not raise missing tests or coverage as a finding.",
                      (specs / "01-s2-1.txt").read_text())

    def test_reviewer_prompts_ask_for_one_plain_git_command_per_call(self):
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        for spec in ("01-s1-1.txt", "01-s2-1.txt"):
            self.assertIn("run nothing else. Run one plain `git` command per call (`git ...` in this worktree, or "
                          "`git -C <repo> ...`), with no `cd`, chaining, loops, pipes or redirects, and read or search "
                          "files with your file tools rather than shell commands.",
                          (self.run_dir / "specs" / spec).read_text())

    def test_a_review_after_an_escalation_is_a_first_review(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        self.assertIn("This is a re-review.", (self.run_dir / "specs" / "01-s1-3.txt").read_text())
        note = self.tmp / "note.md"
        note.write_text("try again\n")
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:g@xhigh"))
        self.assertNotIn("re-review", (self.run_dir / "specs" / "01-s1-4.txt").read_text())


class TreeAndWorkers(Base):
    def test_reviewer_that_edits_is_void_and_replaced(self):
        self.behave("commit", "edit-and-pass", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertTrue(list((self.run_dir / "verdicts").glob("01-void-s1-*.md")))
        self.assertEqual(sh("git", "-C", str(self.impl), "status", "--porcelain"), "")
        self.assertEqual(self.st("TOTAL_FIX_ROUNDS_01"), "0")

    def test_stopped_reviewer_is_replaced(self):
        self.behave("commit", "stopped", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(len(self.calls()), 4)

    def test_uncommitted_work_gets_a_commit_worker_reusing_conversation(self):
        self.behave("dirty", "commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(self.calls()[1]["conversation"], "conv_1")
        self.assertIn("left uncommitted changes", self.calls()[1]["prompt"])

    def test_leftovers_after_one_commit_round_are_removed_not_looped(self):
        self.behave("commit-and-junk", "nocommit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        commit_calls = [c for c in self.calls() if "left uncommitted changes" in c["prompt"]]
        self.assertEqual(len(commit_calls), 1)
        log = (self.run_dir / "mission-log.md").read_text()
        self.assertIn("removed what the commit worker left uncommitted", log)
        self.assertIn("__pycache__/work.cpython-313.pyc", log)

    def test_a_new_round_gets_its_own_commit_round(self):
        self.behave("dirty", "commit-all", "fix", "commit-and-junk", "nocommit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        commit_calls = [c for c in self.calls() if "left uncommitted changes" in c["prompt"]]
        self.assertEqual(len(commit_calls), 2)

    def test_what_a_killed_gate_left_is_removed_not_handed_to_a_commit_worker(self):
        # A gate killed where it could not put the worktree back (SIGKILL, a dead machine) leaves its build output.
        # The next start finds the phase still `check` and a fresh commit round: the output must be removed, not
        # committed onto the feature branch as the Crew's uncommitted work.
        (self.impl / "work.py").write_text("x = 1\n")
        sh("git", "-C", str(self.impl), "add", "work.py")
        sh("git", "-C", str(self.impl), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "work")
        head = self.impl_head()
        self.state.write_text(json.dumps({
            **self.st(), "CURRENT_TASK": "01", "LOOP_01": "check", "PAIR_01": "antigravity:g@high",
            "BASE_SHA_01": self.base, "REVIEW_BASE_SHA_01": self.base, "COMMIT_ROUNDS_01": "0",
            "GATE_RUNNING": f"{head} {self.impl}"}))
        (self.impl / "build-artifact.out").write_text("built\n")
        self.behave("pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual([c for c in self.calls() if "left uncommitted changes" in c["prompt"]], [])
        self.assertEqual(self.st("LAST_MERGED"), head)
        self.assertFalse((self.impl / "build-artifact.out").exists())
        self.assertIsNone(self.st("GATE_RUNNING"))

    def test_a_gate_marks_its_worktree_while_it_runs(self):
        seen = self.tmp / "seen"
        rv = Path(self.st("FLIGHT_MANIFEST"))
        rv.write_text(rv.read_text() + f"VERIFY_2=cp {self.state} {seen}\n")
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        head = self.st("LAST_MERGED")
        self.assertEqual(json.loads(seen.read_text())["GATE_RUNNING"], f"{head} {self.impl}")
        self.assertIsNone(self.st("GATE_RUNNING"))

    def test_no_commits_escalates(self):
        self.behave("nocommit")
        self.expect(20, "ESCALATE")
        self.assertIn("settled succeeded with no commits",
                      (self.run_dir / "verdicts" / "01-history.md").read_text())

    def test_failed_implementer_message_goes_into_history(self):
        self.behave("fail")
        self.expect(20, "ESCALATE")
        self.assertIn("AssertionError: 1 != 2", (self.run_dir / "verdicts" / "01-history.md").read_text())

    def test_consult_on_impl_ask_resumes_and_completes(self):
        self.behave("ask", "commit", "pass", "pass")
        last, _ = self.expect(22, "CONSULT")
        ask_file = Path(last.split()[1])
        self.assertIn("Which edge case", ask_file.read_text())
        ans = self.tmp / "ans.md"
        ans.write_text("Return 42.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        self.assertEqual(self.calls()[1]["conversation"], "conv_1")
        self.assertIn("Return 42.", self.calls()[1]["prompt"])

    def test_consult_on_reviewer_ask_resumes_and_completes(self):
        self.behave("commit", "ask", "pass", "pass")
        last, _ = self.expect(22, "CONSULT")
        ans = self.tmp / "ans.md"
        ans.write_text("That behavior is intended.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        self.assertEqual(self.calls()[2]["conversation"], "conv_2")

    def test_consult_expired_conversation_falls_back_cleanly(self):
        self.behave("ask", "commit", "pass", "pass")
        self.expect(22, "CONSULT")
        w = json.loads(self.world.read_text())
        w["expired_conversations"] = ["conv_1"]
        self.world.write_text(json.dumps(w))
        ans = self.tmp / "ans.md"
        ans.write_text("Return 42.\n" + "z" * 400 + "\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        self.assertEqual(self.calls()[2]["conversation"], "")
        self.assertIn("Return 42.", self.calls()[2]["prompt"])

    def test_large_prompt_spills_to_pointer_file(self):
        (self.docs / "tasks" / "01.md").write_text("Task 01\n" + ("long detail line\n" * 5000))
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertTrue(self.calls()[0]["prompt"].startswith("Read and follow all instructions in "))

    def test_leading_stdout_prefix_and_formatted_markers(self):
        self.behave(
            {"do": "response", "stdout_prefix": "Fetching workspace...\nWarning: cache miss",
             "text": "`ASK: Formatted question?`", "conv_id": "conv_fmt"},
            "commit",
            "fix-formatted",
            "commit",
            "pass",
            "pass",
        )
        self.expect(22, "CONSULT")
        ans = self.tmp / "ans.md"
        ans.write_text("Proceed.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        # fix-formatted review file preserved its Critical finding instead of being overwritten by settle summary
        verdict_file = self.run_dir / "verdicts" / "01-s1-1.md"
        self.assertIn("Critical: bug in foo.py:1.", verdict_file.read_text())

    def test_formatted_failed_marker_escalates(self):
        self.behave("fail-formatted")
        self.expect(20, "ESCALATE")
        self.assertIn("**FAILED:** missing tool xyz", (self.run_dir / "verdicts" / "01-history.md").read_text())

    def test_colon_outside_bold_markers_and_pretty_envelope(self):
        self.behave(
            {"do": "response", "stdout_prefix": "Banner line", "pretty": True,
             "text": "**ASK**: Colon outside bold?", "conv_id": "conv_pretty"},
            "commit",
            "pass",
            "pass",
        )
        self.expect(22, "CONSULT")
        ans = self.tmp / "ans.md"
        ans.write_text("Yes.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))

        self.behave({"do": "response", "text": "**FAILED**: missing colon-outside tool\n", "pretty": True})
        (self.run_dir / "queue.txt").write_text("02\n")
        self.expect(20, "ESCALATE")
        self.assertIn("**FAILED**: missing colon-outside tool",
                      (self.run_dir / "verdicts" / "02-history.md").read_text())

    def test_non_json_error_with_trailing_json_preserves_usage_detection(self):
        self.behave(
            {"do": "response", "raw_stdout": "Fatal: usageLimitReached\n{\"code\": 429}", "rc": 1},
            "commit", "pass", "pass",
        )
        last, _ = self.expect(30, "PROMPT")
        self.assertIn("usageLimitReached", Path(last.split()[1]).read_text())
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")

    def test_non_json_error_with_trailing_status_or_error_json_not_misparsed(self):
        self.behave(
            {"do": "response", "raw_stdout": "Fatal: usageLimitReached\n{\"status\": 500}", "rc": 1},
            "commit", "pass", "pass",
        )
        last, _ = self.expect(30, "PROMPT")
        self.assertIn("usageLimitReached", Path(last.split()[1]).read_text())
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")

        self.behave(
            {"do": "response", "raw_stdout": "Fatal: usageLimitReached\n{\"error\": \"bad request\"}", "rc": 1},
            "commit", "pass", "pass",
        )
        (self.run_dir / "queue.txt").write_text("02\n")
        last, _ = self.expect(30, "PROMPT")
        self.assertIn("usageLimitReached", Path(last.split()[1]).read_text())
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")

    def test_structured_error_dict_does_not_crash(self):
        self.behave({"do": "response", "status": "ERROR", "rc": 1, "error": {"code": 500, "msg": "boom"}})
        self.expect(20, "ESCALATE")
        self.assertIn("boom", (self.run_dir / "verdicts" / "01-history.md").read_text())

    def test_worker_timeout_triggers_stopped_and_escalates(self):
        import time as _time
        s = self.st()
        s["WORKER_TIMEOUT"] = "1"
        self.state.write_text(json.dumps(s))
        self.behave({"do": "response", "spawn_child_sleep": 10, "sleep": 10, "text": "late\n"})
        t0 = _time.monotonic()
        self.expect(20, "ESCALATE")
        self.assertLess(_time.monotonic() - t0, 4.0)
        self.assertIn("timed out after 1s", (self.run_dir / "verdicts" / "01-history.md").read_text())

    def test_take_answer_transitions_out_of_consult_before_resuming(self):
        self.behave("ask", "commit", "pass", "pass")
        self.expect(22, "CONSULT")
        snap = self.tmp / "mid-state.json"
        orig_agy = self.st("AGY")
        wrapper = self.tmp / "check-agy"
        wrapper.write_text(f"#!/bin/sh\n[ -e {snap} ] || cp {self.state} {snap}\nexec {orig_agy} \"$@\"\n")
        wrapper.chmod(0o755)
        self.state.write_text(json.dumps({**self.st(), "AGY": str(wrapper)}))
        ans = self.tmp / "ans.md"
        ans.write_text("Return 42.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        mid = json.loads(snap.read_text())
        self.assertEqual(mid["LOOP_01"], "impl")
        self.assertNotIn("TASK_ASK_FILE_01", mid)

    def test_reviewer_consult_silent_new_conversation_cleans_and_falls_back(self):
        stray = self.impl / "stray_reviewer.txt"
        self.behave(
            "commit",
            "ask",
            {"do": "response", "conv_id": "conv_fresh", "text": "contextless\n", "edit": str(stray)},
            "pass",
            "pass",
        )
        self.expect(22, "CONSULT")
        ans = self.tmp / "ans.md"
        ans.write_text("Expected behavior.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        self.assertFalse(stray.exists())
        self.assertEqual(self.calls()[3]["conversation"], "")
        self.assertIn("Expected behavior.", self.calls()[3]["prompt"])

    def test_impl_consult_silent_new_conversation_cleans_and_falls_back(self):
        stray = self.impl / "stray_impl.txt"
        self.behave(
            {"do": "ask", "conv_id": "conv_impl_1"},
            {"do": "response", "conv_id": "conv_fresh", "text": "contextless\n", "edit": str(stray)},
            "commit",
            "pass",
            "pass",
        )
        self.expect(22, "CONSULT")
        ans = self.tmp / "ans.md"
        ans.write_text("Return 42.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        self.assertFalse(stray.exists())
        calls = self.calls()
        self.assertEqual(calls[1]["conversation"], "conv_impl_1")
        self.assertEqual(calls[2]["conversation"], "")
        self.assertIn("Return 42.", calls[2]["prompt"])
        changed = sh("git", "-C", str(self.impl), "show", "--stat", "--format=", self.st("LAST_MERGED"))
        self.assertNotIn("stray_impl.txt", changed)

    def test_fix_consult_silent_new_conversation_cleans_and_falls_back(self):
        stray = self.impl / "stray_fix_ask.txt"
        self.behave(
            {"do": "commit", "conv_id": "conv_impl_1"},
            "fix",
            {"do": "ask", "conv_id": "conv_impl_1"},
            {"do": "response", "conv_id": "conv_fresh", "text": "contextless\n", "edit": str(stray)},
            "commit",
            "pass",
            "pass",
        )
        self.expect(22, "CONSULT")
        ans = self.tmp / "ans.md"
        ans.write_text("Fix module X.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))
        self.assertFalse(stray.exists())
        calls = self.calls()
        self.assertEqual(calls[3]["conversation"], "conv_impl_1")
        self.assertEqual(calls[4]["conversation"], "")
        self.assertIn("Fix module X.", calls[4]["prompt"])
        changed = sh("git", "-C", str(self.impl), "diff", "--stat", f"{self.base}..{self.st('LAST_MERGED')}")
        self.assertIn("work_1.txt", changed)
        self.assertIn("work_5.txt", changed)
        self.assertNotIn("stray_fix_ask.txt", changed)

    def test_commit_resume_failure_clears_stale_conversation_id_before_fallback(self):
        self.behave(
            {"do": "dirty", "conv_id": "conv_impl_1"},
            {"do": "response", "conv_id": "conv_fresh", "text": "contextless\n"},
            {"do": "response", "raw_stderr": "usageLimitReached: 5-hour limit", "rc": 1},
            "commit-all",
            "pass",
            "pass",
        )
        self.expect(30, "PROMPT")
        self.assertIsNone(self.st().get("IMPL_CONVERSATION_ID_01"))
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")
        self.assertEqual(self.calls()[3]["conversation"], "")

    def test_escalation_impl_consult_fallback_resets_to_reset_sha_not_base(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        step_b = sh("git", "-C", str(self.impl), "rev-parse", "HEAD~2")
        self.assertNotEqual(step_b, self.base)

        note = self.tmp / "note.md"
        note.write_text("keep step B\n")
        stray = self.impl / "stray_esc_impl.txt"
        self.behave(
            {"do": "ask", "conv_id": "conv_esc_1"},
            {"do": "response", "conv_id": "conv_fresh", "text": "contextless\n", "edit": str(stray)},
            "commit",
            "pass",
            "pass",
        )
        self.expect(22, "CONSULT", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {step_b} {note} antigravity:g@xhigh"))
        self.assertEqual(self.st("BASE_SHA_01"), self.base)
        self.assertEqual(self.st("IMPL_START_SHA_01"), step_b)
        self.assertEqual(self.impl_head(), step_b)

        head_snap = self.tmp / "fallback-head.txt"
        orig_agy = self.st("AGY")
        wrapper = self.tmp / "capture-head-agy"
        wrapper.write_text(
            "#!/bin/sh\n"
            "case \" $* \" in *\" --conversation \"*) ;; *)\n"
            f"  [ -e {head_snap} ] || {{ git -C {self.impl} rev-parse HEAD; "
            f"git -C {self.impl} status --porcelain --untracked-files=all; }} > {head_snap}\n"
            ";; esac\n"
            f"exec {orig_agy} \"$@\"\n"
        )
        wrapper.chmod(0o755)
        self.state.write_text(json.dumps({**self.st(), "AGY": str(wrapper)}))

        ans = self.tmp / "ans.md"
        ans.write_text("Continue from step B.\n")
        self.expect(0, "QUEUE_EMPTY", "--answer", str(ans))

        self.assertEqual(head_snap.read_text().splitlines(), [step_b])
        self.assertFalse(stray.exists())
        calls = self.calls()
        self.assertEqual(calls[7]["conversation"], "conv_esc_1")
        self.assertEqual(calls[8]["conversation"], "")
        self.assertIn("Continue from step B.", calls[8]["prompt"])
        merged = self.st("LAST_MERGED")
        self.assertEqual(sh("git", "-C", str(self.impl), "rev-parse", f"{merged}~1"), step_b)
        changed = sh("git", "-C", str(self.impl), "diff", "--stat", f"{self.base}..{merged}")
        self.assertIn("work_1.txt", changed)
        self.assertNotIn("work_3.txt", changed)
        self.assertNotIn("stray_esc_impl.txt", changed)


class InterruptedRounds(Base):
    """A call that finds a Crew round open (a worker of it was running, or about to run, when the last call ended)."""

    PAIR = "antigravity:g@high"

    def interrupted(self, phase="impl", dirty="half.txt", started=True, **state):
        """Leave task 01 as a call killed during a Crew round leaves it; returns the round's spec."""
        name = "01-fix-1.txt" if phase == "fixing" else "01-implement.txt"
        spec = self.run_dir / "specs" / name
        spec.write_text("The round's instructions.\n", encoding="utf-8")
        (self.run_dir / "specs" / "01-implement.txt").touch()
        s = {**self.st(), "CURRENT_TASK": "01", "LOOP_01": phase, "PAIR_01": self.PAIR, "BASE_SHA_01": self.base,
             "LAST_IMPL_SPEC_01": str(spec), "IMPLEMENT_SPEC_01": str(self.run_dir / "specs" / "01-implement.txt"),
             "WORKER_CONV": "conv_live", "WORKER_TAG": spec.stem, **state}
        self.state.write_text(json.dumps({k: v for k, v in s.items() if v is not None}), encoding="utf-8")
        if started:
            self.log_line(f"[progress] 01 {'fix' if phase == 'fixing' else 'impl'} dispatched {self.PAIR}")
            self.log_line(f"[worker] start {spec.stem} (antigravity pid=1) log=/x")
        if dirty:
            (self.impl / dirty).write_text("partial\n", encoding="utf-8")
        return spec

    def log_line(self, line):
        with (self.run_dir / "progress.log").open("a", encoding="utf-8") as f:
            f.write(f"10:00:00 {line}\n")

    def killed_call(self, conv):
        """One advance, killed with SIGKILL while its worker is at work; the worker, which the stream showed in
        conversation conv, dies with it."""
        self.behave({"do": "script", "session_id": conv,
                     "steps": [{"event": {"event": "init", "conversation_id": conv, "init": {}}}, {"sleep": 60}]})
        proc = subprocess.Popen([sys.executable, "-I", str(self.SCRIPT), "--state", str(self.state), "advance"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env={**os.environ, "FAKE_AGY_WORLD": str(self.world)})
        try:
            deadline = time.monotonic() + 20
            while self.st("WORKER_CONV") != conv:
                self.assertIsNone(proc.poll(), "the call ended before it could be killed")
                self.assertLess(time.monotonic(), deadline, "the worker never named its conversation")
                time.sleep(0.05)
        finally:
            proc.kill()
            proc.wait(timeout=10)
            worker = self.st("WORKER_PID")
            if worker:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(int(worker), signal.SIGKILL)

    def interrupted_message(self, why, spec):
        return (f"You were interrupted ({why}). The worktree is as you left it: run git status and git diff before "
                "you change anything, keep what is right, and carry on. "
                + common.RESUME_TASK_SPEC.format(spec=spec.resolve()))

    def merged_files(self):
        return sh("git", "-C", str(self.impl), "log", "--name-only", "--format=", f"{self.base}..HEAD").split()

    def assert_new_worker_with_a_note(self, call, spec, why, n=1):
        """call is a new worker whose spec is the round's, the frame and the note in specs/01-handoff-<n>.md."""
        note = (self.run_dir / "specs" / f"01-handoff-{n}.md").read_text(encoding="utf-8")
        self.assertIn(f"The previous worker on this round stopped because {why}.", note)
        frame = (SKILL / "references" / "templates" / "handoff.txt").read_text(encoding="utf-8")
        combined = self.run_dir / "specs" / "handoff" / spec.name
        self.assertEqual(call["conversation"], "")
        self.assertEqual(call["prompt"], combined.read_text(encoding="utf-8"))
        self.assertEqual(call["prompt"].rstrip("\n"),
                         (spec.read_text(encoding="utf-8")
                          + frame.replace("{{FILE:HANDOFF}}", note.rstrip("\n"))).rstrip("\n"))

    def test_interrupted_impl_keeps_uncommitted_work_and_resumes_the_conversation(self):
        spec = self.interrupted()
        self.behave("commit-all", "pass", "pass")  # commit-all commits only what is there when it runs
        self.expect(0, "QUEUE_EMPTY")
        first = self.calls()[0]
        self.assertEqual((first["conversation"], first["prompt"]),
                         ("conv_live", self.interrupted_message("the run stopped unexpectedly", spec)))
        self.assertIn("half.txt", self.merged_files())
        progress = (self.run_dir / "progress.log").read_text(encoding="utf-8")
        self.assertIn(f"[progress] 01 impl reused {self.PAIR}\n", progress)
        self.assertIn("[worker] start 01-implement-resume (", progress)
        self.assertEqual(self.st("RESUMED_ROUND_01"), "01-implement")
        self.assertEqual(list((self.run_dir / "specs").glob("01-handoff-*")), [])

    def test_a_recorded_conversation_comes_before_the_one_the_worker_named(self):
        # A fix round resumes the implement round's conversation: no worker of its own tag need have started.
        spec = self.interrupted("fixing", IMPL_CONVERSATION_ID_01="conv_impl", WORKER_CONV=None, WORKER_TAG=None,
                                TOTAL_FIX_ROUNDS_01="1", STAGE_FIX_ROUNDS_01_S1="1")
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual((self.calls()[0]["conversation"], self.calls()[0]["prompt"]),
                         ("conv_impl", self.interrupted_message("the run stopped unexpectedly", spec)))
        self.assertEqual(self.st("TOTAL_FIX_ROUNDS_01"), "1")
        self.assertIn("half.txt", self.merged_files())

    def test_another_workers_conversation_is_not_resumed(self):
        spec = self.interrupted(WORKER_TAG="director-start-1")
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assert_new_worker_with_a_note(self.calls()[0], spec, "the run stopped unexpectedly")

    def test_the_message_says_why_the_worker_was_interrupted(self):
        unexpectedly = "the run stopped unexpectedly"
        rows = (("a usage limit", {"USAGE_STEP": "01-implement"}, '{"reason": "paused"}', "a usage limit"),
                ("a limit of a resumed worker", {"USAGE_STEP": "01-implement-resume"}, None, "a usage limit"),
                ("another round's limit", {"USAGE_STEP": "01-s1-1"}, None, unexpectedly),
                ("paused", {}, '{"reason": "paused"}', "the run was paused"),
                ("paused, under a new driver", {},
                 '{"state": "running", "reason": "", "previous_reason": "paused"}', "the run was paused"),
                ("crashed, under a new driver", {},
                 '{"state": "running", "reason": "", "previous_reason": ""}', unexpectedly),
                ("another reason", {}, '{"reason": "error"}', unexpectedly),
                ("a half-written record", {}, '{"reason": "paus', unexpectedly),
                ("no record", {}, None, unexpectedly))
        for name, state, record, why in rows:
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                spec = self.interrupted(**state)
                if record:
                    (self.run_dir / "driver.json").write_text(record, encoding="utf-8")
                self.behave("commit-all", "pass", "pass")
                self.expect(0, "QUEUE_EMPTY")
                self.assertEqual(self.calls()[0]["prompt"], self.interrupted_message(why, spec))

    def test_a_round_is_resumed_only_once(self):
        self.killed_call("conv_first")
        spec = self.run_dir / "specs" / "01-implement.txt"
        (self.impl / "half.txt").write_text("partial\n", encoding="utf-8")
        self.killed_call("conv_resumed")
        self.assertEqual(self.calls()[1]["conversation"], "conv_first")
        self.killed_call("conv_new")
        self.assert_new_worker_with_a_note(self.calls()[2], spec, "the run stopped unexpectedly")
        # A second interruption is handed over from the round's original spec: never a second frame.
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assert_new_worker_with_a_note(self.calls()[3], spec, "the run stopped unexpectedly", n=2)
        self.assertEqual(self.calls()[3]["prompt"].count("A previous worker on this task was interrupted."), 1)
        self.assertIn("half.txt", self.merged_files())

    def test_a_first_round_paused_by_a_signal_is_resumed_in_its_conversation(self):
        # A first round has no IMPL_CONVERSATION_ID yet: only what the runner recorded while the worker ran names its
        # conversation, and a pause, which stops the worker with a signal, must leave it.
        old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in old.items()])
        parse = harnesses.AntigravityAdapter.parse_stream_event

        def paused(obj, acc=None):
            if obj.get("event") == "init":  # the event that names the conversation, which the runner records
                return parse(obj, acc)
            common._on_signal(signal.SIGTERM, None)  # what the driver's signal handler does on pause

        self.behave({"do": "script", "session_id": "conv_first", "steps": [
            {"event": {"event": "init", "conversation_id": "conv_first", "init": {}}},
            {"event": {"event": "step_update", "conversation_id": "conv_first"}}, {"sleep": 60}]})
        with unittest.mock.patch.object(harnesses.AntigravityAdapter, "parse_stream_event", side_effect=paused), \
                self.assertRaises(common.Interrupted):
            self.in_process()
        self.assertIsNone(self.st("IMPL_CONVERSATION_ID_01"))
        spec = self.run_dir / "specs" / "01-implement.txt"
        (self.impl / "half.txt").write_text("partial\n", encoding="utf-8")
        (self.run_dir / "driver.json").write_text('{"state": "running", "reason": "", "previous_reason": "paused"}',
                                                  encoding="utf-8")
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        resumed = self.calls()[1]
        self.assertEqual((resumed["conversation"], resumed["prompt"]),
                         ("conv_first", self.interrupted_message("the run was paused", spec)))
        self.assertIn("half.txt", self.merged_files())

    def test_changed_pair_gets_a_new_worker_with_a_note(self):
        for name, last in (("dispatched", None),
                           ("after a failed resume",
                            f"[progress] 01 impl resume failed; a fresh worker is dispatched {self.PAIR}")):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                spec = self.interrupted(PAIR_01="antigravity:g@xhigh", IMPL_CONVERSATION_ID_01="conv_old")
                if last:
                    self.log_line(last)
                self.behave("commit-all", "pass", "pass")
                self.expect(0, "QUEUE_EMPTY")
                self.assertEqual(self.calls()[0]["model"], "g-xhigh")
                self.assert_new_worker_with_a_note(self.calls()[0], spec, "the run's picks were switched")
                self.assertIn("half.txt", self.merged_files())
                self.assertIn("[progress] 01 impl dispatched antigravity:g@xhigh\n",
                              (self.run_dir / "progress.log").read_text(encoding="utf-8"))

    def in_process(self, hook=None):
        """One advance in this process, so that a hook can watch or stop its workers: the Done it ends with."""
        with unittest.mock.patch.dict(os.environ, {"FAKE_AGY_WORLD": str(self.world)}), \
                unittest.mock.patch.object(common, "launch_hook", hook), \
                contextlib.redirect_stderr(io.StringIO()):
            run_task.Loop(self.state).advance()

    def test_a_new_worker_held_back_leaves_no_old_conversation_to_resume(self):
        # The old pair's conversation must be gone before the new pair's line is logged: a driver that holds the new
        # worker back (nobody listening) would otherwise leave it to be resumed on the new pair.
        self.interrupted(PAIR_01="antigravity:g@xhigh", IMPL_CONVERSATION_ID_01="conv_old")

        def hold(label):
            raise common.Halt("unattended")

        with self.assertRaises(common.Halt):
            self.in_process(hold)
        self.assertEqual([self.st(k) for k in ("IMPL_CONVERSATION_ID_01", "WORKER_CONV", "WORKER_TAG")], [None] * 3)
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(self.calls()[0]["conversation"], "")

    def test_a_resume_held_back_before_its_worker_started_is_still_to_be_tried(self):
        def hold(label):
            raise common.Halt("unattended")

        for name, patch in (("held back", {"launch_hook": hold}), ("not probed", {"strict_launch": True})):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self.interrupted()
                with self.assertRaises((common.Halt, common.Done)), \
                        unittest.mock.patch.object(common, "strict_launch", patch.get("strict_launch", False)):
                    self.in_process(patch.get("launch_hook"))
                self.assertEqual((self.calls(), self.st("RESUMED_ROUND_01")), ([], None))
                self.behave("commit-all", "pass", "pass")
                self.expect(0, "QUEUE_EMPTY")
                self.assertEqual(self.calls()[0]["conversation"], "conv_live")

    def expire(self, conv):
        w = json.loads(self.world.read_text())
        w["expired_conversations"] = [conv]
        self.world.write_text(json.dumps(w))

    def test_resume_failure_falls_back_to_a_new_worker_with_a_note(self):
        spec = self.interrupted("fixing")
        self.expire("conv_live")
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        failed, fresh = self.calls()[:2]
        self.assertEqual(failed["conversation"], "conv_live")
        self.assert_new_worker_with_a_note(fresh, spec, "the run stopped unexpectedly")
        self.assertIn("half.txt", self.merged_files())  # kept for a fix round too
        self.assertIn(f"[progress] 01 fix resume failed; a fresh worker is dispatched {self.PAIR}\n",
                      (self.run_dir / "progress.log").read_text(encoding="utf-8"))

    def test_the_worker_that_replaces_a_failed_resume_is_the_same_step(self):
        # The hook runs once for the step: a driver finishing the step a usage limit interrupted must not stop
        # between the failed resume and the worker that replaces it.
        self.interrupted()
        self.expire("conv_live")
        self.behave("usage")
        labels = []
        with self.assertRaises(common.Done):
            self.in_process(labels.append)
        self.assertEqual((labels, len(self.calls())), (["01-implement-resume"], 2))

    def test_a_run_folder_with_a_space(self):
        spaced = self.tmp / "a run"
        self.run_dir.rename(spaced)
        self.run_dir, self.state = spaced, spaced / "state.json"
        self.state.write_text(json.dumps({**self.st(), "RUN_DIR": str(spaced)}), encoding="utf-8")
        spec = self.interrupted()
        self.expire("conv_live")
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertIn(str(spec.resolve()), self.calls()[0]["prompt"])
        self.assert_new_worker_with_a_note(self.calls()[1], spec, "the run stopped unexpectedly")

    def test_no_note_when_nothing_was_started(self):
        spec = self.interrupted(dirty=None, started=False, WORKER_CONV=None, WORKER_TAG=None)
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual((self.calls()[0]["conversation"], self.calls()[0]["prompt"]),
                         ("", spec.read_text(encoding="utf-8")))
        self.assertEqual(self.st("LAST_IMPL_SPEC_01"), str(spec))
        self.assertEqual(list((self.run_dir / "specs").glob("01-handoff-*")), [])

    def test_a_missing_worktree_is_still_refused(self):
        self.interrupted(IMPL_WORKTREE=str(self.tmp / "gone"), dirty=None)
        self.expect(2, "ERROR")
        self.assertEqual(self.calls(), [])

    def test_a_task_started_again_is_a_new_round(self):
        self.state.write_text(json.dumps({**self.st(), "RESUMED_ROUND_01": "01-implement"}), encoding="utf-8")
        self.behave("usage")
        self.expect(30, "PROMPT")
        self.assertIsNone(self.st("RESUMED_ROUND_01"))


class Prompts(Base):
    def test_usage_limit_prompts_then_retry_carries_on(self):
        self.behave("usage")
        last, _ = self.expect(30, "PROMPT")
        self.assertIn("5-hour limit", Path(last.split()[1]).read_text())
        self.assertEqual(self.st("ATTEMPT_01"), "0")
        self.expect(30, "PROMPT", "--reply", "maybe")
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")

    def test_retry_after_a_usage_limit_resumes_the_crew_conversation(self):
        rows = (("impl", ["usage-edit"], "01-implement", ["commit-all", "pass", "pass"]),
                ("fix", ["commit", "fix", "usage-edit"], "01-fix-1", ["commit-all", "pass", "pass"]))
        for kind, before, tag, after in rows:
            with self.subTest(kind):
                self.doCleanups()
                self.setUp()
                self.behave(*before)
                self.expect(30, "PROMPT")
                limited, n = self.calls()[-1], len(self.calls())
                conv = self.st("IMPL_CONVERSATION_ID_01")
                self.assertTrue(conv)
                self.behave(*after)  # commit-all commits only what is there when it runs
                self.expect(0, "QUEUE_EMPTY", "--reply", "retry")
                resumed = self.calls()[n]
                self.assertEqual(resumed["conversation"], conv)
                self.assertTrue(resumed["prompt"].startswith("You were interrupted (a usage limit). "),
                                resumed["prompt"])
                self.assertIn(self.st("LAST_IMPL_SPEC_01"), resumed["prompt"])
                self.assertNotEqual(resumed["prompt"], limited["prompt"])
                self.assertIn(f"[worker] start {tag}-resume (", (self.run_dir / "progress.log").read_text())
                self.assertIn("stray_usage_edit.txt", sh("git", "-C", str(self.impl), "log", "--name-only",
                                                         "--format=", f"{self.base}..HEAD").split())

    def test_a_second_limit_in_the_round_hands_it_to_a_new_worker(self):
        self.behave("usage-edit", "usage")
        self.expect(30, "PROMPT")
        self.expect(30, "PROMPT", "--reply", "retry")
        self.assertTrue((self.impl / "stray_usage_edit.txt").exists())
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")
        fresh = self.calls()[2]
        self.assertEqual(fresh["conversation"], "")
        self.assertIn("The previous worker on this round stopped because a usage limit.", fresh["prompt"])
        self.assertIn("?? stray_usage_edit.txt", fresh["prompt"])

    def test_rejected_pair_twice_prompts_then_architect_stops(self):
        self.behave("fail")
        self.expect(20, "ESCALATE")
        bad = self.result_file(f"RESULT: ESCALATE {self.base} /dev/null antigravity:big@high")
        self.expect(20, "ESCALATE", "--director-result", bad)
        last, _ = self.expect(30, "PROMPT", "--director-result", bad)
        self.assertIn("rejected twice", Path(last.split()[1]).read_text())
        self.expect(20, "ESCALATE", "--reply", "retry")
        self.expect(40, "STOP", "--director-result", self.result_file("RESULT: STOP"))

    def test_reset_sha_before_base_is_rejected(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        note = self.tmp / "note.md"
        note.write_text("n\n")
        self.expect(20, "ESCALATE", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {self.older} {note} antigravity:g@xhigh"))
        hist = (self.run_dir / "verdicts" / "01-history.md").read_text()
        self.assertIn("not between the task's base", hist)
        self.assertEqual(self.impl_head(), self.st("WORKER_HEAD_01"))

    def test_replan_sha_before_base_is_rejected(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        queue = (self.run_dir / "queue.txt").read_text()
        self.expect(20, "ESCALATE", "--director-result", self.result_file(f"RESULT: REPLAN {self.older} 01b"))
        hist = (self.run_dir / "verdicts" / "01-history.md").read_text()
        self.assertIn("not between the task's base", hist)
        self.assertEqual(self.impl_head(), self.st("WORKER_HEAD_01"))
        self.assertEqual((self.run_dir / "queue.txt").read_text(), queue)

    def test_an_escalate_with_a_short_sha_stores_the_full_sha(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        step_b = sh("git", "-C", str(self.impl), "rev-parse", "HEAD~2")
        note = self.tmp / "note.md"
        note.write_text("n\n")
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {step_b[:7]} {note} antigravity:g@xhigh"))
        self.assertEqual(self.st("IMPL_START_SHA_01"), step_b)

    def test_escalate_sha_off_the_head_line_is_rejected(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        g = lambda *a: sh("git", "-C", str(self.impl), "-c", "user.email=t@t", "-c", "user.name=t", *a)
        head = g("rev-parse", "HEAD")
        g("checkout", "-q", "--detach", self.base)
        (self.impl / "side.txt").write_text("s\n")
        g("add", "side.txt")
        g("commit", "-qm", "side")
        side = g("rev-parse", "HEAD")
        g("checkout", "-q", "--detach", head)
        note = self.tmp / "note.md"
        note.write_text("n\n")
        self.expect(20, "ESCALATE", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {side} {note} antigravity:g@xhigh"))
        self.assertIn("not between the task's base", (self.run_dir / "verdicts" / "01-history.md").read_text())
        self.assertEqual(self.impl_head(), head)

    def test_three_void_reviewers_prompt_retry_or_stop(self):
        self.behave("commit", "stopped", "stopped", "stopped")
        last, _ = self.expect(30, "PROMPT")
        self.assertTrue(last.endswith("retry stop"))
        text = Path(last.split()[1]).read_text()
        self.assertIn("Task 01 stage 1: three reviewers in a row were void", text)
        self.behave("pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")
        self.assertEqual(self.st("VOIDS_01_S1"), "0")

    def test_two_gate_failures_escalate(self):
        self.behave("commit-broken", "commit", "commit")
        self.expect(20, "ESCALATE")
        self.assertEqual(self.st("GATE_FIX_ROUNDS_01"), "2")

    def test_escalation_attempt_resets_fix_counters(self):
        self.behave("commit", "fix", "commit", "fix", "commit", "fix")
        self.expect(20, "ESCALATE")
        note = self.tmp / "note.md"
        note.write_text("n\n")
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:g@xhigh"))
        for k in ("STAGE_FIX_ROUNDS_01_S1", "STAGE_FIX_ROUNDS_01_S2", "GATE_FIX_ROUNDS_01", "TOTAL_FIX_ROUNDS_01"):
            self.assertEqual(self.st(k), "0", k)

    def test_drift_before_task_prompts_and_rebuild_resets(self):
        tree = sh("git", "-C", str(self.main), "rev-parse", "feature^{tree}")
        moved = sh("git", "-C", str(self.main), "-c", "user.email=t@t", "-c", "user.name=t",
                   "commit-tree", tree, "-p", self.base, "-m", "outside")
        sh("git", "-C", str(self.main), "update-ref", "refs/heads/feature", moved)
        last, _ = self.expect(30, "PROMPT")
        self.assertIn("moved by:", Path(last.split()[1]).read_text())
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--reply", "rebuild")
        self.assertEqual(self.st("LAST_MERGED"), self.impl_head())
        self.assertEqual(self.st("BASE_SHA_01"), moved)

    def test_branch_checked_out_blocks_merge(self):
        self.behave("commit", "pass", "pass")
        sh("git", "-C", str(self.main), "switch", "-q", "feature")
        last, _ = self.expect(30, "PROMPT")
        self.assertIn("BRANCH_CHECKED_OUT", Path(last.split()[1]).read_text())
        sh("git", "-C", str(self.main), "switch", "-q", "main")
        _, lines = self.expect(0, "QUEUE_EMPTY", "--reply", "continue")
        self.assertTrue(lines[0].startswith("MERGED 01"))

    def test_usage_limit_on_commit_worker_preserves_uncommitted_work(self):
        self.behave("dirty", "usage", "commit-all", "pass", "pass")
        last, _ = self.expect(30, "PROMPT")
        self.assertTrue(last.endswith(" retry switch pause stop"), last)
        self.expect(41, "PAUSED", "--reply", "pause")
        self.assertEqual(self.expect(30, "PROMPT")[0], last)
        dirty_files = list(self.impl.glob("dirty_*.txt"))
        self.assertEqual(len(dirty_files), 1)
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")
        changed = sh("git", "-C", str(self.impl), "show", "--stat", "--format=", self.st("LAST_MERGED"))
        self.assertIn(dirty_files[0].name, changed)

    def test_usage_limit_on_reviewer_cleans_stray_edits(self):
        self.behave("commit", "usage-edit", "pass", "pass")
        self.expect(30, "PROMPT")
        self.assertFalse((self.impl / "stray_usage_edit.txt").exists())
        self.expect(0, "QUEUE_EMPTY", "--reply", "retry")

    def test_non_consecutive_voids_do_not_trigger_three_in_a_row(self):
        self.behave(
            "commit",
            "stopped", "stopped", "fix",
            "commit",
            "stopped", "pass", "pass",
        )
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(self.st("VOIDS_01_S1"), "0")

    def test_resume_interrupted_reviewing_cleans_and_retries(self):
        s = self.st()
        s.update({
            "CURRENT_TASK": "01",
            "LOOP_01": "reviewing:1",
            "PAIR_01": "antigravity:g@high",
            "BASE_SHA_01": self.base,
            "WORKER_HEAD_01": self.base,
        })
        self.state.write_text(json.dumps(s))
        (self.impl / "stray_mid_review.txt").write_text("oops\n")
        self.behave("pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertFalse((self.impl / "stray_mid_review.txt").exists())
        self.assertEqual(self.st("VOIDS_01_S1"), "0")

    def test_resume_interrupted_committing_preserves_dirty_files_and_reuses(self):
        s = self.st()
        spec = self.run_dir / "specs" / "01-commit-1.txt"
        spec.write_text("Commit uncommitted files.\n")
        s.update({
            "CURRENT_TASK": "01",
            "LOOP_01": "committing",
            "PAIR_01": "antigravity:g@high",
            "BASE_SHA_01": self.base,
            "LAST_IMPL_SPEC_01": str(spec),
            "IMPL_CONVERSATION_ID_01": "conv_commit_resume",
            "COMMIT_ROUNDS_01": "1",
        })
        self.state.write_text(json.dumps(s))
        (self.impl / "dirty_keep.txt").write_text("keep me\n")
        self.behave("commit-all", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(self.calls()[0]["conversation"], "conv_commit_resume")
        changed = sh("git", "-C", str(self.impl), "show", "--stat", "--format=", self.st("LAST_MERGED"))
        self.assertIn("dirty_keep.txt", changed)

    def test_escalation_attempt_resets_no_verdict_counter(self):
        s = self.st()
        s.update({
            "CURRENT_TASK": "01",
            "LOOP_01": "escalating",
            "ATTEMPT_01": "1",
            "PAIR_01": "antigravity:g@high",
            "BASE_SHA_01": self.base,
            "NO_VERDICT_01_S1": "2",
            "VOIDS_01_S1": "2",
            "ESC_INPUT_01": "task 01",
        })
        (self.run_dir / "specs" / "01-implement.txt").write_text("Impl 01.\n")
        self.state.write_text(json.dumps(s))
        note = self.tmp / "note.md"
        note.write_text("n\n")
        # Attempt 2: commit, then first noverdict should get a retry (pass) rather than immediate fix
        self.behave("commit", "noverdict", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:g@xhigh"))
        self.assertEqual(self.st("TOTAL_FIX_ROUNDS_01"), "0")
        self.assertEqual(self.st("NO_VERDICT_01_S1"), "0")


class PicksAndLadder(Base):
    def use_up_ladder(self):
        """Fail the first attempt and both rungs; stop at the third escalation."""
        self.behave("fail", "fail", "fail")
        note = self.tmp / "note.md"
        note.write_text("n\n")
        last, _ = self.expect(20, "ESCALATE")
        self.assertIn("next rung antigravity:g@xhigh", last)
        last, _ = self.expect(20, "ESCALATE", "--director-result",
                               self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:g@xhigh"))
        self.assertIn("attempt 2, next rung antigravity:big@high", last)
        last, _ = self.expect(20, "ESCALATE", "--director-result",
                               self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:big@high"))
        self.assertIn("attempt 3, ladder used up, replan allowed", last)
        return note

    def test_old_format_state_refused(self):
        s = self.st()
        del s["ROLE_DIRECTOR"]
        self.state.write_text(json.dumps(s))
        rc, last, _ = self.adv()
        self.assertEqual((rc, last.split()[:2]), (2, ["ERROR", "OLD_FORMAT_RUN"]))

    def test_bad_usage_exits_64(self):
        for args in (["advance", "--nope"], []):
            r = subprocess.run([sys.executable, "-I", str(self.SCRIPT), "--state", str(self.state), *args],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 64, r.stderr)

    def test_ladder_from_picks(self):
        self.use_up_ladder()
        self.assertEqual(self.st("PAIR_01"), "antigravity:big@high")

    def test_past_ladder_pair_is_probed_first(self):
        note = self.use_up_ladder()
        self.behave("ok", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:small@low"))
        self.assertEqual(self.st("PAIR_01"), "antigravity:small@low")
        self.assertEqual(self.st("LAUNCH_STYLE_antigravity_small_low"), "slug")

    def test_a_past_ladder_escalate_with_a_short_sha_stores_the_full_sha(self):
        note = self.use_up_ladder()
        self.behave("usage")
        self.expect(30, "PROMPT", "--director-result",
                    self.result_file(f"RESULT: ESCALATE {self.base[:7]} {note} antigravity:small@low"))
        self.assertEqual(self.st("ESC_PENDING_01").split("\t")[0], self.base)

    def test_failed_probe_rejects_the_answer(self):
        note = self.use_up_ladder()
        self.behave("fail", "fail")
        last, _ = self.expect(20, "ESCALATE", "--director-result",
                               self.result_file(f"RESULT: ESCALATE {self.base} {note} antigravity:small@low"))
        hist = (self.run_dir / "verdicts" / "01-history.md").read_text()
        self.assertIn("launch test for antigravity:small@low failed; see", hist)
        self.assertIn("probe-antigravity_small_low.md", hist)
        self.assertEqual(self.st("LOOP_01"), "escalating")
        self.assertEqual(self.st("PAIR_01"), "antigravity:big@high")

    def test_launch_uses_recorded_style(self):
        s = self.st()
        s["LAUNCH_STYLE_antigravity_g_high"] = "flag"
        self.state.write_text(json.dumps(s))
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        call = self.calls()[0]
        self.assertEqual((call["model"], call["effort"]), ("g", "high"))


class Replan(Base):
    def setUp(self):
        super().setUp()
        self.state.write_text(json.dumps({**self.st(), "LAUNCH_STYLE_antigravity_small_high": "flag"}))

    def replan_to(self, tid, reviews="antigravity:small@low"):
        (self.run_dir / "queue.txt").write_text("01 02\n")
        self.behave("fail")
        self.expect(20, "ESCALATE")
        self.task(tid, "AC-1", "REPLANNED_FROM=01")
        meta = self.docs / "tasks" / f"{tid}.meta"
        meta.write_text(meta.read_text().replace("antigravity:small@high", reviews))

    def test_replan_review_pairs_are_probed_and_merged(self):
        self.replan_to("01a")
        # probe 01a reviewer, then 01a (commit, pass, pass), then 02 (commit, pass, pass)
        self.behave("ok", "commit", "pass", "pass", "commit", "pass", "pass")
        _, lines = self.expect(0, "QUEUE_EMPTY", "--director-result",
                               self.result_file(f"RESULT: REPLAN {self.base} 01a"))
        self.assertEqual(self.st("LAUNCH_STYLE_antigravity_small_low"), "slug")
        self.assertTrue(any(l.startswith("MERGED 01a ") for l in lines))
        self.assertTrue(any(l.startswith("MERGED 02 ") for l in lines))

    def test_replan_probe_usage_limit_prompts_then_retries(self):
        self.replan_to("01a")
        self.behave("usage")
        last, _ = self.expect(30, "PROMPT", "--director-result", self.result_file(f"RESULT: REPLAN {self.base} 01a"))
        self.assertTrue(last.endswith("retry switch pause stop"), last)
        self.assertIn("test launch of antigravity:small@low", Path(last.split()[1]).read_text())
        self.assertEqual(self.st("META_FAILS"), None)
        self.behave("ok", "commit", "pass", "pass", "commit", "pass", "pass")
        _, lines = self.expect(0, "QUEUE_EMPTY", "--reply", "retry")
        self.assertTrue(any(l.startswith("MERGED 01a ") for l in lines))

    def test_kept_commits_of_a_replan_are_in_the_first_new_tasks_review_range(self):
        (self.run_dir / "queue.txt").write_text("01 02\n")
        self.behave("commit", "fix", "fail")  # 01 commits, stage 1 asks for a fix, the fix round fails
        self.expect(20, "ESCALATE")
        kept = self.impl_head()
        self.assertNotEqual(kept, self.base)
        self.task("01a", "AC-1", "REPLANNED_FROM=01")
        self.behave("commit", "pass", "pass", "commit", "pass", "pass")
        _, lines = self.expect(0, "QUEUE_EMPTY", "--director-result", self.result_file(f"RESULT: REPLAN {kept} 01a"))
        self.assertTrue(any(l.startswith("MERGED 01a ") for l in lines))
        review = [c["prompt"] for c in self.calls()[3:] if "Review range:" in c["prompt"]][0]
        # The reviewers see the kept commit too, not only 01a's own work on top of it.
        self.assertIn(f"Review range: {self.base}..", review)
        self.assertEqual(self.st("BASE_SHA_01a"), kept)  # where 01a's own work started

    def test_a_replan_with_a_short_sha_keeps_its_commits(self):
        (self.run_dir / "queue.txt").write_text("01 02\n")
        self.behave("commit", "fix", "fail")
        self.expect(20, "ESCALATE")
        kept = self.impl_head()
        self.assertNotEqual(kept, self.base)
        self.task("01a", "AC-1", "REPLANNED_FROM=01")
        self.behave("commit", "pass", "pass", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result", self.result_file(f"RESULT: REPLAN {kept[:7]} 01a"))
        self.assertEqual(self.st("BASE_SHA_01a"), kept)  # 01a started on the kept commits, not on LAST_MERGED
        self.assertNotIn("dropped unreviewed commits", (self.run_dir / "mission-log.md").read_text())

    def test_a_replan_sha_that_names_no_commit_is_rejected(self):
        self.replan_to("01a")
        queue = (self.run_dir / "queue.txt").read_text()
        self.expect(20, "ESCALATE", "--director-result", self.result_file("RESULT: REPLAN 0123456789abc 01a"))
        hist = (self.run_dir / "verdicts" / "01-history.md").read_text()
        self.assertIn("reset sha 0123456789abc is not between the task's base", hist)
        self.assertEqual((self.run_dir / "queue.txt").read_text(), queue)

    def test_replan_probe_failure_goes_to_fix_meta(self):
        self.replan_to("01a")
        self.behave("fail", "fail")
        last, _ = self.expect(21, "FIX_META", "--director-result",
                               self.result_file(f"RESULT: REPLAN {self.base} 01a"))
        text = Path(last.split()[1]).read_text()
        self.assertIn("PROBLEM 01a: REVIEW_1 antigravity:small@low failed its test launch; see ", text)
        self.assertIn("PROBLEM 01a: REVIEW_2 antigravity:small@low failed its test launch; see ", text)
        self.assertIn("probe-antigravity_small_low.md", text)
        self.assertEqual(self.st("META_FAILS"), "1")
        self.assertEqual((self.run_dir / "queue.txt").read_text().split(), ["01", "02"])
        self.task("01a", "AC-1", "REPLANNED_FROM=01")
        self.behave("commit", "pass", "pass", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result", self.result_file("RESULT: META_FIXED"))
        self.assertEqual(self.st("META_FAILS"), "0")

    def test_replan_runs_fix_meta_then_replaces_task(self):
        (self.run_dir / "queue.txt").write_text("01 02\n")
        self.behave("fail")
        self.expect(20, "ESCALATE")
        self.task("01a", "AC-1")  # missing REPLANNED_FROM
        last, _ = self.expect(21, "FIX_META", "--director-result",
                              self.result_file(f"RESULT: REPLAN {self.base} 01a"))
        self.assertIn("needs REPLANNED_FROM=01", Path(last.split()[1]).read_text())
        self.expect(21, "FIX_META")
        self.task("01a", "AC-1", "REPLANNED_FROM=01")
        self.behave("commit", "pass", "pass", "commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY", "--director-result", self.result_file("RESULT: META_FIXED"))

    def test_replan_of_a_replanned_task_is_rejected(self):
        self.task("01", "AC-1", "REPLANNED_FROM=00")
        self.behave("fail")
        last, _ = self.expect(20, "ESCALATE")
        self.assertIn("replan not allowed", last)
        self.expect(20, "ESCALATE", "--director-result", self.result_file(f"RESULT: REPLAN {self.base} 01b"))
        self.assertIn("Replan is not allowed", (self.run_dir / "verdicts" / "01-history.md").read_text())


class Yield(Base):
    def advance_in_process(self, hook):
        """Loop.advance as a driver runs it, with hook as common.yield_hook; returns call()'s result."""
        self.addCleanup(setattr, common, "yield_hook", common.yield_hook)
        common.yield_hook = hook

        def body(events):
            loop = run_task.Loop(self.state)
            loop.events = events
            loop.advance()

        with unittest.mock.patch.dict(os.environ, {"FAKE_AGY_WORLD": str(self.world)}):
            with common.hold_run(self.state):
                return common.call(body)

    def test_yield_before_a_task_that_has_not_started(self):
        code, line, events = self.advance_in_process(lambda: True)
        self.assertEqual((code, line, events), (23, "YIELD", []))
        self.assertEqual(common.YIELD, 23)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.st("LOOP_01") or "start", "start")
        self.assertIsNone(self.st("BASE_SHA_01"))
        self.assertEqual((self.run_dir / "queue.txt").read_text().split(), ["01"])

    def test_no_yield_in_the_middle_of_a_task(self):
        (self.run_dir / "queue.txt").write_text("01 02\n")
        self.behave("commit", "pass", "pass", "commit", "pass", "pass")
        asked = []

        def from_the_second_call_on():
            asked.append(self.st("CURRENT_TASK"))
            return len(asked) > 1

        code, line, events = self.advance_in_process(from_the_second_call_on)
        self.assertEqual((code, line), (common.YIELD, "YIELD"))
        self.assertEqual(asked, ["01", "02"])  # asked once for each task, only before it starts
        self.assertEqual([e.split()[:2] for e in events], [["MERGED", "01"]])
        self.assertEqual(len(self.calls()), 3)  # task 01's crew and both reviewers; nothing for task 02
        self.assertEqual((self.st("LOOP_01"), self.st("LOOP_02") or "start"), ("merged", "start"))
        self.assertEqual(self.feature(), self.impl_head())

    def test_script_from_a_shell_never_yields(self):
        self.assertIsNone(common.yield_hook)
        self.behave("commit", "pass", "pass")
        self.expect(common.QUEUE_EMPTY, "QUEUE_EMPTY")


class FinalFix(Base):
    def test_final_fix_task_runs_after_queue_empty(self):
        (self.run_dir / "queue.txt").write_text("01\n")
        self.behave("commit", "pass", "pass")
        self.expect(0, "QUEUE_EMPTY")
        self.task("F1", "none")
        (self.run_dir / "queue.txt").write_text("F1\n")
        head = self.feature()
        self.behave("commit", "pass", "pass")
        _, lines = self.expect(0, "QUEUE_EMPTY")
        self.assertEqual(self.st("BASE_SHA_F1"), head)
        self.assertTrue(lines[0].startswith("MERGED F1"))


if __name__ == "__main__":
    unittest.main(verbosity=1)
