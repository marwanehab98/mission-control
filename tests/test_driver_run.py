"""Tests for the driver's routes for the task loop, the final checks, landing and the report, the user's messages,
runs started on 1.6.0 and a whole run, against the fake CLI. Most drive a run in this process (DriverBase.drive); those
that kill a driver run it as a process of its own. Run: bash tests/run_all.sh"""
import json
import os
import re
import shutil
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

from driver_helpers import SCRIPTS, DriverBase
from helpers import META

sys.path.insert(0, str(SCRIPTS))
import common  # noqa: E402
import driver  # noqa: E402
import runbox  # noqa: E402
import stations  # noqa: E402

DIRECTOR = "antigravity:big@high"
GROUND = "antigravity:small@high"
REPLIES = ["retry", "switch", "pause", "stop"]
# Two stage 1 FIX verdicts with a fix round after each, then a third: the task is escalated.
ESCALATED = ["commit", "fix", "commit", "fix", "commit", "fix"]
JOB = re.compile(r'"JOB: ([a-z0-9-]+)" section|\Amission-control Flight Director job: ([a-z0-9-]+)')


class RunBase(DriverBase):
    """A run in execution, as the set-up leaves it: two queued tasks and every value the Flight Director's specs, the
    final checks and landing name. The test stations are not loaded, so the driver's own report station runs."""

    def setUp(self):
        super().setUp()
        os.environ.pop("MISSION_CONTROL_TEST_STATIONS")  # DriverBase's patch of the environment puts it back
        (self.run_dir / "queue.txt").write_text("01 02\n", encoding="utf-8")
        design, decisions = self.docs / "design.md", self.docs / "decisions.md"
        design.write_text("# Design\n\nCriteria: AC-1 AC-2.\n", encoding="utf-8")
        decisions.write_text("none\n", encoding="utf-8")
        self.set_state(PHASE="execution", STEP="run_task start", STEP3_PROBED="yes", GROUND_CREW_PAIR=GROUND,
                       TOPIC="demo", DATE="2026-11-28", REQUIREMENTS_SOURCE="written", JIRA_KEY="none",
                       REQUIREMENTS_FILE="none", MISSION_NOTES="none", SAFETY_REQUESTED="no", REPOS="none",
                       DEFAULT_BRANCH="main", BASE_BRANCH="main", START_SHA=self.base, START_HOW="branch",
                       INITIAL_BASE_SHA=self.base, PR_TARGET="main", DESIGN_FILE=str(design),
                       DECISIONS_LOG=str(decisions))
        self.relay = self.run_dir / "relay"

    # -- the fake's script

    @staticmethod
    def passes(tasks=1):
        """The workers of tasks that pass first time: the Crew's commit and two passing reviews each."""
        return ["commit", "pass", "pass"] * tasks

    @staticmethod
    def fd(text, **extra):
        """A Flight Director reply."""
        return {"do": "response", "text": f"{text}\n", **extra}

    # -- what happened

    def director_calls(self):
        """(job, input) of each Flight Director call that names its job, in order."""
        found = []
        for call in self.calls():
            m = JOB.search(call["prompt"])
            if m:
                text = re.search(r"^Input: (.*)$", call["prompt"], re.M)
                found.append((m.group(1) or m.group(2), text.group(1) if text else None))
        return found

    def jobs(self):
        return [job for job, _ in self.director_calls()]

    def says(self):
        return [args[0] for kind, args in self.items() if kind == "SAY"]

    def merged(self):
        """The tasks the driver said it merged, in order."""
        return [m.group(1) for m in (re.match(r"Merged task (\S+) at [0-9a-f]{40}\.$", s) for s in self.says()) if m]

    def kinds(self):
        return [kind for kind, _ in self.items()]

    def mission_log(self):
        log = self.run_dir / "mission-log.md"
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def stop_at(self, name):
        """The driver stops as done when it reaches stations.<name>, which then records the arguments it got."""
        reached = []

        def stub(d, *args, **kw):
            reached.append(kw)
            raise driver.Stop("done")

        patcher = unittest.mock.patch.object(stations, name, stub)
        patcher.start()
        self.addCleanup(patcher.stop)
        return reached

    def stop_at_the_report(self):
        reached = []

        def report(d):
            reached.append(d.state().get("STEP"))
            raise driver.Stop("done")

        driver.STATIONS["report"] = report  # DriverBase puts the table back
        return reached

    def assert_stopped(self, reason):
        self.assertEqual(self.stopped(), ("stopped", reason), f"{self.items()}\n{self.output}")


class TaskLoop(RunBase):
    def setUp(self):
        super().setUp()
        patcher = unittest.mock.patch.object(stations, "finish_advance", self.final_checks, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.final = []

    def final_checks(self, d, **kw):
        """Stands in for the final checks: the driver went into them."""
        self.final.append(kw)
        raise driver.Stop("done")

    def test_two_tasks_merge_without_a_stop(self):
        self.behave(*self.passes(2))
        self.drive()
        self.assert_stopped("done")
        self.assertEqual(self.merged(), ["01", "02"], self.output)
        self.assertEqual(self.says()[-1], f"Merged task 02 at {self.feature()}.")
        self.assertNotIn("PROMPT", self.kinds())
        self.assertEqual(len(self.final), 1)  # the queue is empty: the final checks come next
        self.assertEqual((self.run_dir / "queue.txt").read_text(encoding="utf-8").split(), [])
        for line in (f"Merged task 02 at {self.feature()}.", "Merged task 01 at "):
            self.assertIn(f" {line}", self.mission_log())
        self.assertIn(f"[progress] Merged task 02 at {self.feature()}.\n", self.progress())

    def test_escalate_and_fix_meta_round_trips(self):
        note = self.tmp / "note.md"
        note.write_text("steps 1-2 done\n", encoding="utf-8")
        self.task("02a", "AC-2")  # without REPLANNED_FROM: the plan's validation rejects it
        meta = self.docs / "tasks" / "02a.meta"
        fixed = META.format(title="Task 02a", acs="AC-2", extra="REPLANNED_FROM=02\n")
        self.behave(*ESCALATED, self.fd(f"RESULT: ESCALATE HEAD {note} antigravity:g@xhigh"), *self.passes(),
                    *ESCALATED, self.fd("RESULT: REPLAN HEAD 02a"),
                    self.fd("RESULT: META_FIXED", edit=str(meta), edit_text=fixed), *self.passes())
        self.drive()
        self.assert_stopped("done")
        self.assertEqual(self.jobs(), ["escalate", "escalate", "fix-meta"], self.output)
        first_escalation, _, fix_meta = [text for _, text in self.director_calls()]
        self.assertEqual(first_escalation, "task 01, tier standard, attempt 1, next rung antigravity:g@xhigh, replan "
                                           f"allowed, history {self.run_dir / 'verdicts' / '01-history.md'}")
        self.assertIn("needs REPLANNED_FROM=02", Path(fix_meta).read_text(encoding="utf-8"))
        self.assertEqual(self.merged(), ["01", "02a"], self.output)
        self.assertIn("g-xhigh", [c["model"] for c in self.calls()])  # the escalation attempt ran on its rung
        self.assertEqual(len(self.final), 1)

    def test_consult_round_trip(self):
        answer = self.tmp / "answer.md"
        answer.write_text("Use the strict reading.\n", encoding="utf-8")
        self.behave("ask", self.fd(f"RESULT: ANSWER {answer}"), *self.passes(2))
        self.drive()
        self.assert_stopped("done")
        ask = next((self.run_dir / "asks").glob("01-impl-*.md"))
        self.assertEqual(self.director_calls(), [("consult", str(ask))], self.output)
        resumed = self.calls()[2]
        self.assertEqual(resumed["conversation"], "conv_1")
        self.assertIn("Use the strict reading.", resumed["prompt"])
        self.assertEqual(self.merged(), ["01", "02"])

    def test_a_loop_prompt_stops_and_its_word_goes_back_to_the_loop(self):
        void = {"do": "response", "text": "VERDICT: PASS\n", "edit": "stray.txt"}  # a reviewer that edits is void
        self.behave("commit", void, void, void)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.items()[-1], ("PROMPT", [self.st("PROMPT_FILE_01"), "retry", "stop"]), self.output)
        self.assertIsNone(self.st("DRIVER_PROMPT"))  # the loop asked it, not the driver
        self.assertEqual(len(self.calls()), 4)
        self.answer("reply-word", "retry")
        self.behave("pass", "pass", *self.passes())
        self.drive()
        self.assert_stopped("done")
        self.assertIn("Check that every requirement", self.calls()[4]["prompt"])  # a new stage 1 reviewer
        self.assertEqual(self.merged(), ["01", "02"], self.output)

    def test_stop_goes_to_the_report(self):
        report = self.stop_at_the_report()
        self.behave(*ESCALATED, self.fd("RESULT: STOP"))
        self.drive()
        self.assert_stopped("done")
        self.assertEqual((self.jobs(), len(report), self.final), (["escalate"], 1, []), self.output)
        self.assertEqual(len(self.calls()), 7)  # nothing more was dispatched

    def usage_asked(self, who="A worker on task 01", detail=None):
        """The last item is the driver's own usage-limit prompt, naming who hit the limit once."""
        kind, (path, *words) = self.items()[-1]
        self.assertEqual((kind, words, self.st("DRIVER_PROMPT")), ("PROMPT", REPLIES, "usage"), self.output)
        first = Path(path).read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first, f"{who} hit its model's usage limit: {detail or self.st('USAGE_DETAIL')}")
        return path

    def test_a_usage_limit_in_the_task_loop_is_asked_by_the_driver_and_retry_answers_the_loop(self):
        self.behave("usage")
        self.drive()
        self.assert_stopped("needs-user")
        self.usage_asked()
        self.assertEqual((self.st("USAGE_RETRY_CALL"), self.st("LOOP_01")), ("task", "prompt:usage-limit"))
        self.answer("reply-word", "retry")
        self.behave(*self.passes(2))
        self.drive()
        self.assert_stopped("done")
        self.assertEqual(self.merged(), ["01", "02"], self.output)

    def test_the_other_replies_at_a_loops_usage_prompt_go_to_the_loop(self):
        report = self.stop_at_the_report()
        self.behave("usage")
        self.drive()
        for word, reason, last in (("switch", "needs-user", "SWITCH"), ("pause", "paused", "PROMPT")):
            with self.subTest(word):
                self.answer("reply-word", word)
                self.drive()
                self.assert_stopped(reason)
                self.assertEqual(self.items()[-1][0], last, self.output)
                self.assertIn(f"[progress] 01 prompt usage-limit: {word}\n", self.progress())  # the loop took it
                self.drive()  # nothing was changed: the next driver shows the loop's prompt again
                self.assert_stopped("needs-user")
                self.usage_asked()
        self.answer("reply-word", "stop")
        self.drive()
        self.assert_stopped("done")
        self.assertEqual((len(report), len(self.calls())), (1, 1), self.output)

    def test_a_usage_prompt_opened_without_a_recorded_limit_takes_the_loops_detail(self):
        # A run 1.6.0 stopped at the loop's usage prompt: no USAGE_DETAIL was recorded, only the loop's prompt file.
        self.behave("usage")
        self.drive()
        self.assert_stopped("needs-user")
        loop_prompt = Path(self.st("PROMPT_FILE_01")).read_text(encoding="utf-8").splitlines()[0]
        detail = loop_prompt.split(": ", 1)[1]
        self.set_state(STATE_VERSION=None, USAGE_DETAIL=None, USAGE_PAIR=None, DRIVER_PROMPT=None,
                       USAGE_RETRY_CALL=None, DELIVERED_ANSWER=None, INBOX_POS=None)
        shutil.rmtree(self.run_dir / "outbox")
        self.drive()
        self.assert_stopped("needs-user")
        self.usage_asked(detail=detail)

    def test_an_escalation_attempt_on_an_unprobed_pair_is_test_launched_and_goes_on(self):
        # The loop has used the Flight Director's answer when it finds the pair unprobed, so the call made again after
        # the test launch must not hand it the answer a second time.
        self.clear_styles("antigravity:g@xhigh")
        note = self.tmp / "note.md"
        note.write_text("n\n", encoding="utf-8")
        self.behave(*ESCALATED, self.fd(f"RESULT: ESCALATE HEAD {note} antigravity:g@xhigh"), "ok", *self.passes(2))
        self.drive()
        self.assert_stopped("done")
        self.assertNotIn("ERROR", self.kinds(), self.items())
        self.assertIn("This is a launch test.", self.calls()[7]["prompt"])
        self.assertEqual(self.merged(), ["01", "02"], self.output)

    def test_a_merge_is_said_even_when_the_driver_stops_before_the_next_worker(self):
        launches = []

        def clock():
            launches.append(1)  # read once per worker about to start: nobody listens when task 02's Crew is due
            return time.time() + (10 ** 6 if len(launches) > 3 else 0)

        self.behave(*self.passes())
        self.drive(clock=clock)
        self.assert_stopped("unattended")
        self.assertEqual((self.merged(), len(self.calls())), (["01"], 3), self.output)

    def test_a_prompt_file_in_a_run_folder_with_a_space_keeps_its_path(self):
        spaced = self.tmp / "my runs" / "run"
        spaced.parent.mkdir()
        old = str(self.run_dir)
        shutil.move(old, spaced)
        self.run_dir, self.state, self.relay = spaced, spaced / "state.json", spaced / "relay"
        s = {k: v.replace(old, str(spaced)) if isinstance(v, str) else v for k, v in self.st().items()}
        self.state.write_text(json.dumps(s), encoding="utf-8")
        void = {"do": "response", "text": "VERDICT: PASS\n", "edit": "stray.txt"}
        self.behave("commit", void, void, void)
        self.drive()
        self.assert_stopped("needs-user")
        path = self.st("PROMPT_FILE_01")
        self.assertIn(" ", path)
        self.assertEqual(self.items()[-1], ("PROMPT", [path, "retry", "stop"]), self.output)


if __name__ == "__main__":
    unittest.main()
