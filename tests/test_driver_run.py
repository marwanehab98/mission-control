"""Tests for the driver's routes for the task loop, the final checks, landing and the report, the user's messages,
runs started on 1.6.0 and a whole run, against the fake CLI. Most drive a run in this process (DriverBase.drive); those
that kill a driver run it as a process of its own. Run: bash tests/run_all.sh"""
import inspect
import json
import os
import re
import shutil
import sys
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

import test_driver_design  # for the expression that finds a docstring's status words
from driver_helpers import SCRIPTS, DriverBase
from helpers import CATALOG, META, SKILL, sh

sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SKILL / "animation"))
import common  # noqa: E402
import cues  # noqa: E402
import driver  # noqa: E402
import probe  # noqa: E402
import run_design  # noqa: E402
import run_director  # noqa: E402
import run_finish  # noqa: E402
import run_task  # noqa: E402
import runbox  # noqa: E402
import stations  # noqa: E402
import switch  # noqa: E402

DIRECTOR = "antigravity:big@high"
FIXTURES = SKILL / "tests" / "fixtures" / "state-1.6.0"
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
        self.output = ""  # what the last drive in this process printed, shown by a failing assert

    # -- the fake's script

    @staticmethod
    def passes(tasks=1):
        """The workers of tasks that pass first time: the Crew's commit and two passing reviews each."""
        return ["commit", "pass", "pass"] * tasks

    @staticmethod
    def fd(text, **extra):
        """A Flight Director reply."""
        return {"do": "response", "text": f"{text}\n", **extra}

    # -- the run

    def move_to_a_spaced_folder(self):
        """Move the run into a folder whose path has a space, and point its state there."""
        spaced = self.tmp / "my runs" / "run"
        spaced.parent.mkdir()
        old = str(self.run_dir)
        shutil.move(old, spaced)
        self.run_dir, self.state, self.relay = spaced, spaced / "state.json", spaced / "relay"
        s = {k: v.replace(old, str(spaced)) if isinstance(v, str) else v for k, v in self.st().items()}
        self.state.write_text(json.dumps(s), encoding="utf-8")

    def commit(self, repo, name):
        (Path(repo) / name).write_text(f"{name}\n", encoding="utf-8")
        sh("git", "-C", str(repo), "add", name)
        sh("git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", name)
        return sh("git", "-C", str(repo), "rev-parse", "HEAD")

    def branch_exists(self, repo, name):
        return sh("git", "-C", str(repo), "branch", "--list", name) != ""

    def merged_work(self):
        """A task's commit on the feature branch, as the task loop leaves it: the branch is ahead of main."""
        head = self.commit(self.impl, "work.txt")
        sh("git", "-C", str(self.main), "update-ref", "refs/heads/feature", head)
        self.set_state(LAST_MERGED=head)

    def at_final_checks(self):
        """Every queued task is merged: the final checks are next."""
        self.merged_work()
        (self.run_dir / "queue.txt").write_text("\n", encoding="utf-8")
        self.set_state(STEP="run_finish start")

    def at_landing(self, **values):
        """The final checks passed: landing is next, at item 4."""
        self.merged_work()
        (self.run_dir / "queue.txt").write_text("\n", encoding="utf-8")
        log = self.run_dir / "verify-1.log"
        log.write_text("passed\n", encoding="utf-8")
        self.set_state(PHASE="finish", STEP="5 4", FIN_PHASE="verified", VERIFY_LOG=str(log),
                       FIN_VERIFY_LOG=str(log), **values)

    def landing_file(self):
        """The KEY=VALUE lines of the file the open LANDING names."""
        kind, (path,) = self.items()[-1]
        self.assertEqual((kind, path), ("LANDING", str(self.run_dir / "landing.txt")), f"{self.items()}\n{self.output}")
        return common.read_meta(path)

    def pr_ready(self):
        title, body = self.pr_files(self.tmp / "pr-title.txt", self.tmp / "pr-body.md")
        return self.fd(f"RESULT: PR_READY {title} {body}"), f"{title} {body}"

    @staticmethod
    def pr_files(*paths):
        """The files a pr job writes, which the driver hands on only once they are there."""
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{path.name}\n", encoding="utf-8")
        return paths

    def report_reply(self):
        report = self.relay / "report.md"
        report.write_text("The run is done.\n", encoding="utf-8")
        return self.fd(f"RESULT: REPORT {report}"), str(report)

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
        patcher = unittest.mock.patch.object(stations, "finish_advance", self.final_checks)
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
        said = [line for line in self.progress().splitlines() if "[progress] Merged task " in line]
        self.assertEqual((len(said), [cues.parse_line(line) for line in said]), (2, [None, None]))  # no second merge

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
        # A pause is confirmed with the words the session says for "capcom: pause".
        for word, reason, last in (("switch", "needs-user", "SWITCH"), ("pause", "paused", "SAY")):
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

    def test_a_loop_prompt_file_that_cannot_be_read_is_still_asked(self):
        half, gone = self.run_dir / "results" / "prompt-8.md", self.run_dir / "results" / "prompt-9.md"
        half.write_text("", encoding="utf-8")  # half written: nothing of it yet
        self.set_state(USAGE_DETAIL="5-hour limit reached")
        for line in (f"PROMPT {half} retry switch pause stop", f"PROMPT {gone} retry stop"):
            with self.subTest(line=line):
                with self.assertRaises(driver.Stop) as stop:
                    stations.route(driver.Driver(self.state), "task", common.PROMPT, line)
                self.assertEqual(stop.exception.reason, "needs-user")
                if str(half) in line:
                    self.usage_asked("A worker", "5-hour limit reached")
                else:
                    self.assertEqual(self.items()[-1], ("PROMPT", [str(gone), "retry", "stop"]))

    def test_a_prompt_file_in_a_run_folder_with_a_space_keeps_its_path(self):
        self.move_to_a_spaced_folder()
        void = {"do": "response", "text": "VERDICT: PASS\n", "edit": "stray.txt"}
        self.behave("commit", void, void, void)
        self.drive()
        self.assert_stopped("needs-user")
        path = self.st("PROMPT_FILE_01")
        self.assertIn(" ", path)
        self.assertEqual(self.items()[-1], ("PROMPT", [path, "retry", "stop"]), self.output)


class FinalChecks(RunBase):
    def test_verified_leads_to_landing(self):
        self.at_final_checks()
        reply, words = self.pr_ready()
        self.behave("pass", reply)
        self.drive()
        self.assert_stopped("needs-user")
        log = self.run_dir / "verify-1.log"
        self.assertEqual(self.landing_file(), {"VERIFY_LOG": str(log), "MODE": "pr", "PUSH_NOW": "no",
                                               "PR_READY": words})
        self.assertEqual((self.st("STEP"), self.st("VERIFY_LOG"), self.st("BASE_DRIFT_OK"), self.st("WAITING_ON")),
                         ("5 4", str(log), "yes", "user"))
        self.assertEqual(self.director_calls()[-1], ("pr", str(log)))
        self.assertEqual(self.calls()[-1]["model"], "small-high")  # GROUND_CREW_PAIR

    def test_pr_files_with_spaces_stay_quoted_in_the_landing_file(self):
        self.at_landing()
        title, body = self.pr_files(self.tmp / "pr files" / "title.txt", self.tmp / "pr files" / "body.md")
        self.behave(self.fd(f'RESULT: PR_READY "{title}" "{body}"'))
        self.drive()
        self.assertEqual(self.landing_file()["PR_READY"], f'"{title}" "{body}"')

    def test_no_remote_written_run_skips_the_pr_job(self):
        self.at_final_checks()
        self.set_state(START_HOW="no-remote")
        self.behave("pass")
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.landing_file(), {"VERIFY_LOG": str(self.run_dir / "verify-1.log"), "MODE": "no-remote",
                                               "PUSH_NOW": "no"})
        self.assertEqual((self.jobs(), len(self.calls())), ([], 1), self.output)

    def test_final_fix_task_runs_the_queue_and_returns_to_the_final_review(self):
        self.at_final_checks()
        self.task("F1", "none")
        answer, _ = self.pr_ready()
        self.behave("fix", self.fd("RESULT: FINAL_FIX F1"), *self.passes(), "pass", answer)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.landing_file()["MODE"], "pr")
        self.assertEqual((self.merged(), self.jobs()), (["F1"], ["final-review", "pr"]), self.output)
        review = self.calls()[5]["prompt"]
        self.assertIn("This is a re-review. A final-fix task followed the previous final review.", review)
        self.assertEqual(self.st("PHASE"), "finish")

    def test_a_driver_that_comes_back_before_a_queued_final_fix_is_built_builds_it_first(self):
        # The final checks set STEP back to run_finish as they queue the fix: a driver that stops before the task loop
        # has taken the fix up (a kill, or a message that waits) must not start a new final review without it.
        self.at_final_checks()
        self.task("F1", "none")
        (self.run_dir / "queue.txt").write_text("F1\n", encoding="utf-8")
        self.set_state(STEP="run_finish review", FIN_PHASE="review", FIN_FIX="F1", PHASE="finish")
        answer, _ = self.pr_ready()
        self.behave(*self.passes(), "pass", answer)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertIn("Task F1", self.calls()[0]["prompt"])  # the fix's Crew first, then the review
        self.assertEqual(self.merged(), ["F1"], self.output)

    def test_a_run_folder_with_a_space_is_landed_and_reported(self):
        self.move_to_a_spaced_folder()
        self.at_final_checks()
        answer = self.run_dir / "my answer.md"
        answer.write_text("Read it strictly.\n", encoding="utf-8")
        reply, _ = self.pr_ready()
        self.behave("ask", self.fd(f"RESULT: ANSWER {answer}"), {"do": "response", "text": "VERDICT: PASS\n"}, reply)
        self.drive()
        self.assert_stopped("needs-user")
        ask = next((self.run_dir / "asks").glob("finish-final-review-*.md"))
        self.assertEqual(self.director_calls()[0], ("consult", str(ask)), self.output)
        self.assertEqual(self.landing_file()["VERIFY_LOG"], str(self.run_dir / "verify-1.log"))
        _, last, lines = self.autopilot("wait")
        self.assertEqual(last, f'LANDING "{self.run_dir / "landing.txt"}"', lines)
        self.answer("landed", "kept")
        closing, report = self.report_reply()
        self.behave(closing)
        self.drive()
        self.assert_stopped("done")
        self.assertEqual(self.items()[-1], ("DONE", [report]), self.output)
        self.assertEqual(self.director_calls()[-1], ("report", f"{self.run_dir / 'mission-log.md'} "
                                                              f"{self.run_dir / 'costs.md'}"))

    def test_consult_verification_failure_and_the_final_checks_prompt_round_trip(self):
        self.at_final_checks()
        (self.docs / "flight-manifest.txt").write_text("FEATURE_BRANCH=feature\nVERIFY_1=false\n",
                                                        encoding="utf-8")
        answer = self.tmp / "answer.md"
        answer.write_text("Read it strictly.\n", encoding="utf-8")
        self.behave("ask", self.fd(f"RESULT: ANSWER {answer}"), "pass", self.fd("RESULT: FINAL_CLEAN"))
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.jobs(), ["consult", "verification-failed"], self.output)
        self.assertIn("Read it strictly.", self.calls()[2]["prompt"])
        self.assertEqual(self.items()[-1], ("PROMPT", [self.st("FIN_PROMPT_FILE"), "continue", "stop"]))
        self.answer("reply-word", "continue")
        reply, _ = self.pr_ready()
        self.behave(reply)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.landing_file()["VERIFY_LOG"], str(self.run_dir / "verify-1.log"))

    def test_a_usage_limit_in_the_final_checks_is_asked_and_retried(self):
        self.at_final_checks()
        self.behave("usage")
        self.drive()
        self.assert_stopped("needs-user")
        kind, (path, *words) = self.items()[-1]
        self.assertEqual((kind, words, self.st("USAGE_RETRY_CALL")), ("PROMPT", REPLIES, "finish"), self.output)
        self.assertTrue(Path(path).read_text(encoding="utf-8").startswith(
            f"The final reviewer hit its model's usage limit: {self.st('USAGE_DETAIL')}\n"))
        self.answer("reply-word", "retry")
        reply, _ = self.pr_ready()
        self.behave("pass", reply)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.items()[-1][0], "LANDING")


class Landing(RunBase):
    BASE_MOVED = ('`main` moved while this run worked. Reply "continue" to land the branch as it is (a PR will show '
                  'any conflicts), or "keep" to keep the branch without landing it.')

    def offer(self, *behaviors, **values):
        """A driver that comes to the LANDING."""
        self.at_landing(**values)
        self.behave(*behaviors)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.items()[-1][0], "LANDING", self.output)

    def assert_done(self, report):
        self.assert_stopped("done")
        self.assertEqual(self.items()[-1], ("DONE", [report]), self.output)
        self.assertEqual((self.st("PHASE"), self.st("WAITING_ON"), self.st("STEP")), ("done", "", "5 7"))
        self.assertTrue((self.run_dir / "costs.md").is_file())

    def test_base_ahead_asks_continue_or_keep(self):
        self.commit(self.main, "moved.txt")  # main has moved on since the run started
        self.at_landing()
        self.drive()
        self.assert_stopped("needs-user")
        kind, (path, *words) = self.items()[-1]
        self.assertEqual((kind, words, self.st("DRIVER_PROMPT")), ("PROMPT", ["continue", "keep"], "base-drift"))
        text = Path(path).read_text(encoding="utf-8")
        self.assertRegex(text, r"\ABASE_AHEAD 1 [0-9a-f]{40} local\n  [0-9a-f]+ moved.txt\n")
        self.assertTrue(text.endswith(f"\n\n{self.BASE_MOVED}\n"), text)
        self.assertEqual((self.calls(), self.st("BASE_DRIFT_OK")), ([], None))
        reply, _ = self.pr_ready()
        self.answer("reply-word", "continue")
        self.behave(reply)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual((self.landing_file()["MODE"], self.st("BASE_DRIFT_OK")), ("pr", "yes"))
        # The same question answered with keep: no PR and no landing, but the clean-up and the report.
        shutil.rmtree(self.run_dir / "outbox")
        shutil.rmtree(self.run_dir / "inbox")
        self.set_state(STEP="5 4", BASE_DRIFT_OK=None, DELIVERED_ANSWER=None, INBOX_POS=None)
        self.drive()
        self.answer("reply-word", "keep")
        reply, report = self.report_reply()
        self.behave(reply)
        self.drive()
        self.assert_done(report)
        self.assertNotIn("LANDING", self.kinds())
        self.assertFalse(self.impl.exists())
        self.assertTrue(self.branch_exists(self.main, "feature"))
        self.assertIn("landing: the target moved, and the user kept the feature branch without landing it\n",
                      self.mission_log())

    def test_a_base_check_that_cannot_run_is_shown_and_landing_goes_on(self):
        reply, _ = self.pr_ready()
        self.offer(reply, PR_TARGET="nosuch")
        self.assertIn("usage: no branch nosuch locally or on origin", self.says())
        self.assertIsNone(self.st("BASE_DRIFT_OK"))

    def test_landed_with_a_pr_closes_jira_removes_the_worktree_and_reports(self):
        pr, _ = self.pr_ready()
        self.offer(pr, REQUIREMENTS_SOURCE="jira", JIRA_KEY="PAY-1")
        self.assertEqual(self.landing_file()["PUSH_NOW"], "yes")
        self.answer("landed", "pr=https://example.test/pr/1")
        reply, report = self.report_reply()
        outcome = 'RESULT: JIRA_DONE Commented on PAY-1. No transition meant "in review" - the status is unchanged.'
        self.behave(self.fd(outcome), reply)
        self.drive()
        self.assert_done(report)
        self.assertEqual(self.director_calls()[-2:],
                         [("jira-close", "https://example.test/pr/1"),
                          ("report", f"{self.run_dir / 'mission-log.md'} {self.run_dir / 'costs.md'}")])
        self.assertEqual([c["model"] for c in self.calls()[-2:]], ["small-high", "small-high"])
        for line in ("PR https://example.test/pr/1", outcome):  # the report reads it: the whole line
            self.assertIn(f" {line}\n", self.mission_log())
        self.assertFalse(self.impl.exists())
        self.assertFalse(self.branch_exists(self.main, "impl"))
        self.assertTrue(self.branch_exists(self.main, "feature"))  # a PR's branch stays

    def test_merged_local_deletes_the_feature_branch(self):
        self.offer(START_HOW="no-remote")
        head = self.st("LAST_MERGED")
        sh("bash", str(SCRIPTS / "merge-local.sh"), str(self.main), "main", "feature")  # the session merges
        self.answer("landed", "merged-local")
        reply, report = self.report_reply()
        self.behave(reply)
        self.drive()
        self.assert_done(report)
        self.assertEqual(self.jobs(), ["report"])
        self.assertFalse(self.impl.exists())
        self.assertFalse(self.branch_exists(self.main, "feature"))
        self.assertEqual(sh("git", "-C", str(self.main), "rev-parse", "main"), head)
        self.assertIn(" landing: merged locally into main\n", self.mission_log())

    def test_a_failed_removal_of_the_worktree_is_shown_and_the_branch_is_kept(self):
        self.offer(START_HOW="no-remote")
        (self.impl / "untracked.txt").write_text("left behind\n", encoding="utf-8")  # git refuses to remove it
        sh("bash", str(SCRIPTS / "merge-local.sh"), str(self.main), "main", "feature")
        self.answer("landed", "merged-local")
        reply, report = self.report_reply()
        self.behave(reply)
        self.drive()
        self.assert_done(report)
        failure = next(s for s in self.says() if s.startswith("remove-impl: "))
        self.assertIn("contains modified or untracked files", failure)
        self.assertTrue(self.branch_exists(self.main, "feature"))

    def test_an_answered_landing_is_not_offered_again(self):
        # A driver killed after it took the answer and before it came to item 5: the session has landed already.
        pr, _ = self.pr_ready()
        self.offer(pr, REQUIREMENTS_SOURCE="jira", JIRA_KEY="PAY-1")
        self.answer("landed", "pr=https://example.test/pr/2")
        question = self.outbox()[-1]["n"]
        self.set_state(DELIVERED_ANSWER=question, INBOX_POS=self.inbox()[-1]["n"])
        reply, report = self.report_reply()
        self.behave(self.fd("RESULT: JIRA_DONE nothing to move"), reply)
        self.drive()
        self.assert_done(report)
        self.assertEqual(self.jobs(), ["pr", "jira-close", "report"], self.output)
        self.assertEqual(self.kinds().count("LANDING"), 1)
        self.assertIn(" PR https://example.test/pr/2\n", self.mission_log())

    def test_a_half_written_answer_stops_the_driver_and_nothing_is_offered_again(self):
        self.offer(START_HOW="no-remote")
        question = self.outbox()[-1]["n"]
        bad = self.run_dir / "inbox" / "0001.json"
        bad.parent.mkdir(exist_ok=True)
        bad.write_text('{"v": 1, "n": 1, "kind": "landed", "args": ["pr=h', encoding="utf-8")
        self.set_state(DELIVERED_ANSWER=question, INBOX_POS=1)
        self.drive()
        self.assert_stopped("error")
        self.assertEqual(self.items()[-1], ("ERROR", [f"BAD_RECORD {bad}"]), self.output)
        self.assertEqual((self.kinds().count("LANDING"), self.jobs(), self.impl.exists()), (1, [], True))

    def test_a_report_already_shown_ends_the_run_without_a_second_one(self):
        self.at_landing()
        self.set_state(STEP="5 7")
        runbox.emit(self.run_dir, "DONE", "/r/report.md")
        self.drive()
        self.assert_stopped("done")
        self.assertEqual((self.calls(), self.st("PHASE"), self.kinds()), ([], "done", ["DONE"]), self.output)

    def reset_records(self):
        for name in ("outbox", "inbox"):
            shutil.rmtree(self.run_dir / name, ignore_errors=True)
        self.set_state(DELIVERED_ANSWER=None, INBOX_POS=None)

    def test_a_run_stopped_in_landing_with_no_answer_on_record_carries_on(self):
        # 1.6.0 kept no record of the session's answer: its jira-close job names the links, and no branch is deleted.
        self.at_landing(REQUIREMENTS_SOURCE="jira", JIRA_KEY="PAY-1")
        link = "https://example.test/pr/3"
        for name, step, last_job, sent in (("at item 5, its job sent", "5 5", "jira-close", [("jira-close", link)]),
                                           ("at item 5, its job not sent", "5 5", "pr", []),
                                           ("at item 6", "5 6", "pr", [])):
            with self.subTest(name):
                self.reset_records()
                self.world.write_text(json.dumps({"seq": 0, "behaviors": [], "calls": []}), encoding="utf-8")
                self.set_state(PHASE="finish", STEP=step, LAST_JOB=last_job, LAST_JOB_INPUT=link)
                closing, report = self.report_reply()
                self.behave(*[self.fd("RESULT: JIRA_DONE done") for _ in sent], closing)
                self.drive()
                self.assert_done(report)
                self.assertEqual(self.director_calls()[:-1], sent, self.output)
                self.assertEqual(self.jobs()[-1], "report")
                self.assertTrue(self.branch_exists(self.main, "feature"))

    def test_a_branch_git_will_not_delete_is_shown_and_one_already_deleted_is_left_be(self):
        self.offer(START_HOW="no-remote")
        sh("bash", str(SCRIPTS / "merge-local.sh"), str(self.main), "main", "feature")
        sh("git", "-C", str(self.main), "checkout", "-q", "-b", "elsewhere", self.base)  # the branch is not in HEAD
        self.answer("landed", "merged-local")
        closing, report = self.report_reply()
        self.behave(closing)
        self.drive()
        self.assert_done(report)
        refused = [text for text in self.says() if text.startswith("git branch -d feature: error: ")]
        self.assertEqual(len(refused), 1, self.says())
        # A driver that comes back to item 6 once the branch is gone says nothing about it.
        sh("git", "-C", str(self.main), "branch", "-q", "-D", "feature")
        (self.run_dir / "outbox" / f"{self.outbox()[-1]['n']:04d}.json").unlink()  # the DONE: the run is not over
        self.set_state(PHASE="finish", STEP="5 6")
        closing, report = self.report_reply()
        self.behave(closing)
        self.drive()
        self.assert_done(report)
        self.assertEqual([text for text in self.says() if "branch" in text], refused)

    def test_a_failed_check_script_in_landing_is_shown(self):
        real = common.tool

        def tool(name, *args):
            return (3, f"{name} broke") if name in failing else real(name, *args)

        for failing, reason, emitted in ((("base-drift.sh",), "error", ("ERROR", ["base-drift: base-drift.sh broke"])),
                                         (("costs.py",), "done", ("SAY", ["costs.py: costs.py broke"]))):
            with self.subTest(failing):
                self.reset_records()
                if failing == ("costs.py",):
                    self.set_state(STEP="5 7")
                    self.behave(self.report_reply()[0])
                else:
                    self.at_landing()
                with unittest.mock.patch.object(common, "tool", side_effect=tool):
                    self.drive()
                self.assert_stopped(reason)
                self.assertIn(emitted, self.items())

    def test_a_landing_step_or_word_with_no_route_is_an_error(self):
        for name, values, question, emitted in (
                ("an unknown item", {"STEP": "5 9"}, None, "UNROUTED state STEP=5 9"),
                ("an unknown base-drift word", {"STEP": "5 4", "DRIVER_PROMPT": "base-drift"}, ("PROMPT", "later"),
                 "UNROUTED prompt base-drift later"),
                ("a loop prompt outside the loops", {"STEP": "5 4"}, ("PROMPT", "retry"),
                 "UNROUTED answer PROMPT at STEP=5 4")):
            with self.subTest(name):
                self.reset_records()
                self.set_state(**{"PHASE": "finish", "DRIVER_PROMPT": None, **values})
                if question:
                    runbox.emit(self.run_dir, question[0], "/r/prompt.md", question[1])
                    self.answer("reply-word", question[1])
                self.drive()
                self.assert_stopped("error")
                self.assertEqual(self.items()[-1], ("ERROR", [emitted]), self.output)

    def test_a_stop_in_the_design_phase_reports_in_the_design_conversation(self):
        self.set_state(PHASE="design", STEP="run_design job", DIRECTOR_CONVERSATION_ID="dir_1",
                       DIRECTOR_KEEP_OPEN="yes")
        runbox.request(self.run_dir, "stop", session="test")
        reply, report = self.report_reply()
        self.behave(reply)
        self.drive()
        self.assert_done(report)
        self.assertEqual((self.calls()[0]["conversation"], self.jobs()), ("dir_1", ["report"]), self.output)


class MultiRepoLanding(RunBase):
    def setUp(self):
        super().setUp()
        self.ws = self.tmp / "ws"
        impl_root = self.tmp / "impl root"
        values = {"REPOS": "api web-app", "WORKSPACE_DIR": str(self.ws), "IMPL_WORKTREE": str(impl_root),
                  "FEATURE_BRANCH": "feature"}
        for name, key in (("api", "api"), ("web-app", "web_app")):
            repo = self.ws / name
            repo.mkdir(parents=True)
            sh("git", "-C", str(repo), "init", "-q", "-b", "main")
            base = self.commit(repo, "readme.txt")
            sh("git", "-C", str(repo), "branch", "feature", base)
            wt = impl_root / name
            sh("git", "-C", str(repo), "worktree", "add", "-q", "-b", "mission/demo-impl", str(wt), "feature")
            values.update({f"REPO_PATH_{key}": str(repo), f"PR_TARGET_{key}": "main", f"IMPL_WT_{key}": str(wt),
                           f"INITIAL_BASE_SHA_{key}": base, f"LAST_MERGED_{key}": base, f"START_HOW_{key}": "branch"})
        head = self.commit(impl_root / "api", "api.txt")  # a task merged into api; web-app is not touched
        sh("git", "-C", str(self.ws / "api"), "update-ref", "refs/heads/feature", head)
        values["LAST_MERGED_api"] = head
        log = self.run_dir / "verify-1.log"
        log.write_text("passed\n", encoding="utf-8")
        (self.run_dir / "queue.txt").write_text("\n", encoding="utf-8")
        self.set_state(PHASE="finish", STEP="5 4", VERIFY_LOG=str(log), **values)
        self.pr_files(self.tmp / "pr-manifest.txt")

    def test_a_touched_repo_lands_and_only_its_merged_branch_is_deleted(self):
        self.commit(self.ws / "web-app", "moved.txt")  # not touched: its target is not checked
        manifest = self.tmp / "pr-manifest.txt"
        self.behave(self.fd(f"RESULT: PR_READY {manifest}"))
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.landing_file()["PR_READY"], str(manifest))
        sh("bash", str(SCRIPTS / "merge-local.sh"), str(self.ws / "api"), "main", "feature")
        self.answer("landed", "api:merged-local")
        reply, report = self.report_reply()
        self.behave(reply)
        self.drive()
        self.assert_stopped("done")
        self.assertEqual(self.items()[-1], ("DONE", [report]), self.output)
        self.assertEqual((self.branch_exists(self.ws / "api", "feature"),
                          self.branch_exists(self.ws / "web-app", "feature"),
                          (self.tmp / "impl root").exists()), (False, True, False), self.output)
        self.assertIn(" landing: api: merged locally into main\n", self.mission_log())

    def test_a_touched_repos_moved_target_is_named_and_its_pr_logged(self):
        self.commit(self.ws / "api", "moved.txt")
        self.drive()
        self.assert_stopped("needs-user")
        text = Path(self.items()[-1][1][0]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("api:\nBASE_AHEAD 1 "), text)
        self.assertIn("`main` moved while this run worked.", text)
        self.answer("reply-word", "continue")
        self.behave(self.fd(f"RESULT: PR_READY {self.tmp / 'pr-manifest.txt'}"))
        self.drive()
        self.answer("landed", "api:pr=https://example.test/api/pr/7")
        reply, _ = self.report_reply()
        self.behave(reply)
        self.drive()
        self.assert_stopped("done")
        self.assertIn(" PR https://example.test/api/pr/7\n", self.mission_log())
        self.assertTrue(self.branch_exists(self.ws / "api", "feature"))

    def test_the_pr_job_is_skipped_only_when_no_touched_repo_can_open_a_pr(self):
        for how, source, mode in (("no-remote", "written", "no-remote"), ("no-remote", "jira", "pr"),
                                  ("branch", "written", "pr")):
            with self.subTest(how=how, source=source):
                self.set_state(STEP="5 4", START_HOW_api=how, REQUIREMENTS_SOURCE=source, JIRA_KEY="PAY-1")
                self.set_state(DELIVERED_ANSWER=len(self.outbox()))
                if mode == "pr":
                    self.behave(self.fd(f"RESULT: PR_READY {self.tmp / 'pr-manifest.txt'}"))
                self.drive()
                self.assertEqual(self.landing_file()["MODE"], mode)


class Messages(RunBase):
    """A message the user sends while a run is under way goes to the Flight Director as job user-message."""

    def message(self, n=1, text="Also cover the empty case.\n"):
        path = self.relay / f"{n:03d}-from-user.md"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def send(self, path):
        runbox.request(self.run_dir, "message", [path], session="test")

    def drive_bounded(self, rounds=40):
        """drive(), failing rather than hanging when the driver goes round and round."""
        real, went = driver.Driver.where, []

        def where(d):
            went.append(1)
            if len(went) > rounds:
                raise driver.Stop("error", "round and round")
            real(d)

        with unittest.mock.patch.object(driver.Driver, "where", where):
            self.drive()
        self.assertLessEqual(len(went), rounds, f"the driver went round and round\n{self.items()}")

    def after_the_worker(self, spec_part, *requests):
        """Write these requests once the worker whose spec's name holds spec_part has settled: they come after the
        last worker launch before whatever comes next."""
        real = common.WorkerRunner.run

        def run(runner, spec, *args, **kwargs):
            result = real(runner, spec, *args, **kwargs)
            if spec_part in Path(str(spec)).name:
                for kind, *values in requests:
                    runbox.request(self.run_dir, kind, values, session="test")
            return result

        patcher = unittest.mock.patch.object(common.WorkerRunner, "run", run)
        patcher.start()
        self.addCleanup(patcher.stop)

    def loop_calls(self):
        """The moved argument of each task loop call."""
        seen, real = [], run_task.Loop.advance

        def advance(loop, director_result=None, reply_word=None, answer_path=None, moved=False):
            seen.append(moved)
            return real(loop, director_result, reply_word, answer_path, moved)

        patcher = unittest.mock.patch.object(run_task.Loop, "advance", advance)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def order(self):
        """What each worker call was: a Flight Director job, or the task a Crew or a reviewer worked on."""
        found = []
        for call in self.calls():
            m = JOB.search(call["prompt"])
            task = re.search(r"\b(?:Task|Summary) (01|02|F1)\b", call["prompt"])  # stage 2 takes the summary
            found.append((m.group(1) or m.group(2)) if m else task.group(1) if task else "final" if
                         "final reviewer" in call["prompt"] else "?")
        return found

    def test_message_queued_during_task_1_is_sent_before_task_2_starts(self):
        moved = self.loop_calls()
        self.stop_at("finish_advance")
        message = self.message()

        def send_while_the_crew_sleeps():
            self.wait_until(lambda: len(self.calls()) == 1, "task 01's Crew")
            self.send(message)

        sender = threading.Thread(target=send_while_the_crew_sleeps)
        sender.start()
        self.behave({"do": "response", "text": "done\n", "sleep": 1.5, "edit": "work01.py"}, "commit-all", "pass",
                    "pass", self.fd("RESULT: NOTED"), *self.passes())
        self.drive_bounded()
        sender.join()
        self.assert_stopped("done")
        # Task 01 finishes every round and merges; the Flight Director hears of the message before task 02's Crew.
        self.assertEqual(self.order(), ["01", "01", "01", "01", "user-message", "02", "02", "02"], self.output)
        self.assertEqual(self.director_calls(), [("user-message", message)])
        self.assertEqual(moved, [False, True])  # task 02's loop call is told the docs moved
        self.assertEqual((self.merged(), driver.pending_messages(self.st()), self.st("DOCS_MOVED")),
                         (["01", "02"], [], None))

    def test_message_with_no_loop_running_is_sent_at_the_next_start(self):
        moved = self.loop_calls()
        self.stop_at("finish_advance")
        message = self.message()
        self.send(message)  # while no driver runs
        self.behave(self.fd("RESULT: NOTED"), *self.passes(2))
        self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual(self.order()[:2], ["user-message", "01"], self.output)
        self.assertEqual((self.director_calls(), moved), ([("user-message", message)], [True]))

    def test_a_message_that_comes_during_a_tasks_last_review_is_sent_before_the_next_task(self):
        # No worker of task 01 starts after it: only the task loop's yield can still see it in time.
        self.stop_at("finish_advance")
        message = self.message()
        self.after_the_worker("01-s2-", ("message", message))
        self.behave(*self.passes(), self.fd("RESULT: NOTED"), *self.passes())
        self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual(self.order(), ["01"] * 3 + ["user-message"] + ["02"] * 3, self.output)

    def test_two_messages_are_both_sent_in_order_before_the_next_task(self):
        self.stop_at("finish_advance")
        first, second = self.message(1), self.message(2)
        self.after_the_worker("01-s2-", ("message", first), ("message", second))
        self.behave(*self.passes(), self.fd("RESULT: NOTED"), self.fd("RESULT: NOTED"), *self.passes())
        self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual(self.director_calls(), [("user-message", first), ("user-message", second)], self.output)
        self.assertEqual(self.order()[3:6], ["user-message", "user-message", "02"])

    def test_a_cut_off_message_job_at_a_tasks_start_is_sent_again(self):
        # A driver killed while the job ran left WAITING_ON=director: the task loop yields, and the job must be sent
        # rather than yielded to forever.
        self.stop_at("finish_advance")
        message = self.message()
        self.set_state(PENDING_MESSAGES=driver.join_messages([message]), WAITING_ON="director",
                       LAST_JOB="user-message", LAST_JOB_INPUT=message)
        self.behave(self.fd("RESULT: NOTED"), *self.passes(2))
        self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual(self.order()[:2], ["user-message", "01"], self.output)

    def test_a_message_during_the_last_task_is_sent_before_the_final_checks(self):
        message = self.message()
        self.after_the_worker("02-s2-", ("message", message))
        reply, _ = self.pr_ready()
        self.behave(*self.passes(2), self.fd("RESULT: NOTED"), "pass", reply)
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual(self.order()[6:], ["user-message", "final", "pr"], self.output)

    def test_messages_during_the_final_review_are_sent_before_landing(self):
        self.at_final_checks()
        first, second = self.message(1), self.message(2)
        self.after_the_worker("final-review-", ("message", first), ("message", second))
        reply, _ = self.pr_ready()
        self.behave("pass", self.fd("RESULT: NOTED"), self.fd("RESULT: NOTED"), reply)
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual(self.jobs(), ["user-message", "user-message", "pr"], self.output)
        self.assertEqual(self.items()[-1][0], "LANDING")

    def message_during_landing(self, worker):
        """A message that comes while this job of landing runs goes to the Flight Director before the report."""
        self.at_landing(REQUIREMENTS_SOURCE="jira", JIRA_KEY="PAY-1")
        message = self.message()
        self.after_the_worker(worker, ("message", message))
        reply, _ = self.pr_ready()
        self.behave(reply)
        self.drive_bounded()
        self.answer("landed", "pr=https://example.test/pr/1")
        closing, report = self.report_reply()
        self.behave(self.fd("RESULT: JIRA_DONE done"), self.fd("RESULT: NOTED"), closing)
        self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual(self.jobs(), ["pr", "jira-close", "user-message", "report"], self.output)
        self.assertEqual(self.items()[-1], ("DONE", [report]))

    def test_a_message_that_comes_during_the_pr_job_is_sent_before_the_report(self):
        # It comes before the LANDING is answered; the answer is delivered first, as rule 3 comes before rule 10.
        self.message_during_landing("director-pr-")

    def test_a_message_that_comes_during_jira_close_is_sent_before_the_report(self):
        # jira-close is the last worker before the report: nothing else reads the request in time.
        self.message_during_landing("director-jira-close-")

    def test_a_half_written_request_met_at_the_yield_stops_the_driver_with_one_error(self):
        bad = self.run_dir / "inbox" / "0001.json"
        real = common.WorkerRunner.run

        def run(runner, spec, *args, **kwargs):
            result = real(runner, spec, *args, **kwargs)
            if "01-s2-" in Path(str(spec)).name:
                bad.parent.mkdir(exist_ok=True)
                bad.write_text('{"v": 1, "n": 1, "kind": "mess', encoding="utf-8")
            return result

        self.behave(*self.passes(2))
        with unittest.mock.patch.object(common.WorkerRunner, "run", run):
            self.drive_bounded()
        self.assert_stopped("error")
        self.assertEqual([args for kind, args in self.items() if kind == "ERROR"], [[f"BAD_RECORD {bad}"]])
        self.assertEqual((self.merged(), len(self.calls())), (["01"], 3), self.output)

    def test_a_stop_read_as_the_final_checks_end_goes_to_the_report(self):
        self.at_final_checks()
        self.set_state(START_HOW="no-remote")  # nothing else would start a worker before the LANDING
        real = run_finish.Finish.advance

        def advance(finish, *args, **kwargs):
            try:
                return real(finish, *args, **kwargs)
            finally:
                runbox.request(self.run_dir, "stop", session="test")

        closing, report = self.report_reply()
        self.behave("pass", closing)
        with unittest.mock.patch.object(run_finish.Finish, "advance", advance):
            self.drive_bounded()
        self.assert_stopped("done")
        self.assertNotIn("LANDING", self.kinds(), self.output)
        self.assertEqual((self.items()[-1], self.jobs()), (("DONE", [report]), ["report"]))

    def test_a_message_waiting_when_a_final_fix_is_queued_does_not_skip_the_fix(self):
        self.at_final_checks()
        self.task("F1", "none")
        message = self.message()
        self.after_the_worker("director-final-review-", ("message", message))
        reply, _ = self.pr_ready()
        self.behave("fix", self.fd("RESULT: FINAL_FIX F1"), self.fd("RESULT: NOTED"), *self.passes(), "pass", reply)
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual(self.order(), ["final", "final-review", "user-message", "F1", "F1", "F1", "final", "pr"],
                         self.output)
        self.assertEqual(self.merged(), ["F1"])

    def test_no_message_is_sent_while_the_design_flight_directors_first_job_is_open(self):
        # At STEP 2 design the job has led nowhere yet: the station resends it through a fallback. A message sent
        # first would become that job, and every fallback after it would resend it forever.
        self.set_state(PHASE="design", STEP="2 design", LAST_JOB="lens-done", LAST_JOB_INPUT="/r/lens-1.md",
                       DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes", WAITING_ON=None)
        message = self.message()
        self.send(message)
        relay = self.relay / "001-to-user.md"
        relay.write_text("Pick one.\n", encoding="utf-8")
        self.behave(self.fd("RESULT: RESUMED", conv_id="dir_2"), self.fd(f"RESULT: RELAY {relay}", conv_id="dir_2"))
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual(self.jobs(), ["resume", "lens-done"], self.output)
        self.assertEqual(driver.pending_messages(self.st()), [message])

    def in_design(self, **values):
        """The design phase, with the Flight Director's conversation dir_1 open."""
        self.set_state(PHASE="design", DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes", **values)

    def at_the_first_design_job(self):
        """STEP 2 design with job start open in dir_1: a driver resumes that job there."""
        self.in_design(STEP="2 design", LAST_JOB="start", LAST_JOB_INPUT="none", DIRECTOR_PAIR=DIRECTOR)

    def concepts(self):
        """The file the Flight Director asks the lens pass on."""
        path = self.tmp / "concepts.md"
        path.write_text("concepts\n", encoding="utf-8")
        return path

    def relay_to_user(self, n=1):
        path = self.relay / f"{n:03d}-to-user.md"
        path.write_text("Pick one.\n", encoding="utf-8")
        return path

    def in_dir_1(self, text):
        """A reply of the design Flight Director."""
        return self.fd(text, conv_id="dir_1")

    def conversations(self):
        """The conversation of each call director_calls() lists."""
        return [call["conversation"] for call in self.calls() if JOB.search(call["prompt"])]

    def test_a_message_queued_during_a_design_relay_goes_before_the_next_design_job(self):
        # The design loop's routes call each other from one job to the next, so only a design loop that holds its next
        # job back brings the driver to rule 10 before the plan is approved.
        self.at_the_first_design_job()
        self.behave(self.in_dir_1(f"RESULT: RELAY {self.relay_to_user()}"))
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual((self.st("STEP"), self.jobs()), ("2 design", ["start"]), self.output)

        message = self.message(2)
        self.send(message)
        reply = self.relay / "001-from-user.md"
        reply.write_text("Approach A\n", encoding="utf-8")
        self.answer("reply-file", str(reply))
        self.behave(self.in_dir_1(f"RESULT: NEED lens {self.concepts()}"), "write-output",
                    self.in_dir_1("RESULT: NOTED"), self.in_dir_1(f"RESULT: RELAY {self.relay_to_user(3)}"))
        self.drive_bounded()
        self.assert_stopped("needs-user")
        lens_done = ("lens-done", str(self.run_dir / "lens-1.md"))
        self.assertEqual((self.director_calls()[1:], driver.pending_messages(self.st()), self.st("DOCS_MOVED")),
                         ([("user-message", message), lens_done], [], None), self.output)
        self.assertEqual(self.conversations(), ["dir_1"] * 3)
        self.assertEqual(self.mission_log().count(
            "a message waits: it goes to the Flight Director before the design loop's lens-done\n"), 1)

    def test_a_message_that_comes_after_the_design_worker_is_read_when_the_design_loop_returns(self):
        # No worker starts between the lens worker and the route of the design loop's next job, so only a read as the
        # design loop returns sees the message before that job is sent.
        self.at_the_first_design_job()
        message = self.message()
        self.after_the_worker("lens-1.txt", ("message", message))
        self.behave(self.in_dir_1(f"RESULT: NEED lens {self.concepts()}"), "write-output",
                    self.in_dir_1("RESULT: NOTED"), self.in_dir_1(f"RESULT: RELAY {self.relay_to_user()}"))
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual((self.jobs(), driver.pending_messages(self.st())),
                         (["start", "user-message", "lens-done"], []), self.output)

    def test_a_message_that_comes_during_a_design_consult_goes_before_the_consult(self):
        self.at_the_first_design_job()
        message = self.message()
        self.after_the_worker("lens-1.txt", ("message", message))
        answer = self.tmp / "answer.md"
        answer.write_text("Use the strict reading.\n", encoding="utf-8")
        out = self.run_dir / "lens-1.md"
        # The resumed worker is sent only the answer, so the fake is told where its output goes.
        self.behave(self.in_dir_1(f"RESULT: NEED lens {self.concepts()}"), "ask", self.in_dir_1("RESULT: NOTED"),
                    self.in_dir_1(f"RESULT: ANSWER {answer}"),
                    {"do": "response", "text": "written\n", "edit": str(out)},
                    self.in_dir_1(f"RESULT: RELAY {self.relay_to_user()}"))
        self.drive_bounded()
        self.assert_stopped("needs-user")
        ask = next((self.run_dir / "asks").glob("design-*.md"))
        self.assertEqual((self.director_calls()[1:], driver.pending_messages(self.st())),
                         ([("user-message", message), ("consult", str(ask)), ("lens-done", str(out))], []),
                         self.output)
        self.assertEqual(self.mission_log().count(
            "a message waits: it goes to the Flight Director before the design loop's consult\n"), 1)

    def test_a_design_job_resent_with_its_job_still_open_does_not_wait_for_the_message(self):
        # A driver killed during a design job's call left WAITING_ON=director, and rule 10 sends nothing then. A design
        # loop that held the job back all the same would be sent round with rule 10 for ever.
        concepts, message = self.concepts(), self.message()
        self.in_design(STEP="run_design job", DESIGN_PHASE="job", DESIGN_LINE=f"DIRECTOR_JOB lens-done {concepts}",
                       DOCS_HEAD=self.base, WAITING_ON="director", PENDING_MESSAGES=driver.join_messages([message]))
        self.behave(self.in_dir_1(f"RESULT: RELAY {self.relay_to_user()}"))
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual((self.director_calls(), self.conversations()),
                         ([("lens-done", str(concepts))], ["dir_1"]), self.output)
        self.assertEqual(driver.pending_messages(self.st()), [message])

    def test_a_saved_noted_result_leaves_no_job_open_so_the_next_message_goes_before_landing(self):
        # A driver stopped between the Flight Director's NOTED, at the end of the final checks, and acting on it.
        self.at_landing()
        sent, queued = self.message(1), self.message(2)
        saved = self.run_dir / "results" / "director-1.md"
        saved.write_text("RESULT: NOTED\n", encoding="utf-8")
        self.set_state(LAST_JOB="user-message", LAST_JOB_INPUT=sent, LAST_DIRECTOR_RESULT=f"RESULT {saved}",
                       PENDING_MESSAGES=driver.join_messages([sent, queued]), WAITING_ON="director")
        reply, _ = self.pr_ready()
        self.behave(self.fd("RESULT: NOTED"), reply)
        self.drive_bounded()
        self.assert_stopped("needs-user")
        self.assertEqual(self.director_calls(), [("user-message", queued), self.director_calls()[-1]], self.output)
        self.assertEqual(self.jobs(), ["user-message", "pr"])

    def test_noted_drops_only_the_message_that_was_sent(self):
        # A 1.6.0 session sent its own user-message job, which no PENDING_MESSAGES names: a message queued since must
        # still be sent.
        self.stop_at("finish_advance")
        message = self.message()
        saved = self.run_dir / "results" / "director-1.md"
        saved.write_text("RESULT: NOTED\n", encoding="utf-8")
        self.set_state(LAST_JOB="user-message", LAST_JOB_INPUT="/r/000-from-user.md",
                       LAST_DIRECTOR_RESULT=f"RESULT {saved}", PENDING_MESSAGES=driver.join_messages([message]),
                       WAITING_ON="director")
        self.behave(self.fd("RESULT: NOTED"), *self.passes(2))
        self.drive_bounded()
        self.assert_stopped("done")
        self.assertEqual(self.director_calls(), [("user-message", message)], self.output)


class WholeRun(DriverBase):
    """A run from its test launches to the closing report, with every question answered as a session would."""

    def setUp(self):
        super().setUp()
        os.environ.pop("MISSION_CONTROL_TEST_STATIONS")  # the driver's own stations only
        self.clear_styles()  # as intake leaves it: no pair has been test-launched
        self.set_state(PHASE="design", STEP="1 probe", TOPIC="demo", DATE="2026-11-28", REQUIREMENTS_SOURCE="written",
                       JIRA_KEY="none", REQUIREMENTS_FILE="none", MISSION_NOTES="none", SAFETY_REQUESTED="no",
                       REPOS="none", DEFAULT_BRANCH="main", BASE_BRANCH="main", START_SHA=self.base,
                       START_HOW="branch")
        (self.run_dir / "queue.txt").unlink()  # the set-up writes it
        self.relay = self.run_dir / "relay"

    def play(self, replies):
        """Drive the run, one driver at a time, answering the one question each stops at with the next reply, until
        it asks nothing more. Returns the kinds of the questions, in order."""
        asked = []
        while True:
            self.drive()
            waiting = [i for i in self.outbox() if i["awaits"] and runbox.answer_for(self.run_dir, i["n"]) is None]
            if not waiting:
                return asked
            (question,) = waiting
            asked.append(question["kind"])
            self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
            kind, args = replies.pop(0)
            runbox.request(self.run_dir, kind, args, session="test", answers=question["n"])

    def counted(self, calls):
        """Count the calls of every loop, probe.py and run_director.py, and every Driver.run."""
        targets = {"Design": (run_design.Design, "advance"), "Loop": (run_task.Loop, "advance"),
                   "Finish": (run_finish.Finish, "advance"), "probe": (probe, "run_advance"),
                   "run_director": (run_director, "run_cmd"), "Driver.run": (driver.Driver, "run")}
        for name, (where, attribute) in targets.items():
            real = getattr(where, attribute)

            def counting(*args, _name=name, _real=real, **kwargs):
                calls[_name] = calls.get(_name, 0) + 1
                return _real(*args, **kwargs)

            patcher = unittest.mock.patch.object(where, attribute, counting)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_full_run_stops_only_where_the_user_is_needed(self):
        calls = {}
        self.counted(calls)
        manifest = self.commit_plan()
        concepts = self.tmp / "concepts.md"
        concepts.write_text("concepts\n", encoding="utf-8")
        relay, reply = self.relay / "001-to-user.md", self.relay / "001-from-user.md"
        relay.write_text("Pick an approach.\n", encoding="utf-8")
        reply.write_text("Approach A\n", encoding="utf-8")
        title, body = RunBase.pr_files(self.tmp / "pr-title.txt", self.tmp / "pr-body.md")
        closing = self.relay / "report.md"
        closing.write_text("Done.\n", encoding="utf-8")

        def fd(text):
            return {"do": "response", "text": f"{text}\n", "conv_id": "dir_1"}

        self.behave("ok", "ok", "ok", fd(f"RESULT: RELAY {relay}"), fd(f"RESULT: NEED lens {concepts}"),
                    "write-output", fd(f"RESULT: PLAN_APPROVED {manifest}"), "ok",
                    *["commit", "pass", "pass"] * 2, "pass", fd(f"RESULT: PR_READY {title} {body}"),
                    fd(f"RESULT: REPORT {closing}"))
        asked = self.play([("reply-file", [str(reply)]), ("landed", ["pr=https://example.test/pr/1"])])
        self.assertEqual(asked, ["RELAY", "LANDING"], f"{self.items()}\n{self.output}")
        self.assertEqual(self.items()[-1], ("DONE", [str(closing)]), self.output)
        self.assertEqual((self.stopped(), self.st("PHASE")), (("stopped", "done"), "done"))
        self.assertEqual(calls["Driver.run"], 3, calls)
        self.assertEqual(sorted(calls), ["Design", "Driver.run", "Finish", "Loop", "probe", "run_director"], calls)
        self.assertEqual(json.loads(self.world.read_text())["behaviors"], [])  # every scripted worker ran
        log = sh("git", "-C", str(self.main), "log", "--format=%s", f"{self.base}..mission-feature").splitlines()
        self.assertEqual(len(log), 2, log)
        self.assertFalse(Path(self.st("IMPL_WORKTREE")).exists())
        says = [args[0] for kind, args in self.items() if kind == "SAY"]
        self.assertEqual([x.split(" at ")[0] for x in says if x.startswith("Merged task ")],
                         ["Merged task 01", "Merged task 02"])


class LongRun(RunBase):
    """One driver takes however many Flight Director round trips a run has: its loop calls do not pile up on Python's
    stack."""

    def consult(self):
        """A worker that asks, and the Flight Director's answer to it."""
        answer = self.tmp / "answer.md"
        answer.write_text("Use the strict reading.\n", encoding="utf-8")
        return ["ask", self.fd(f"RESULT: ANSWER {answer}")]

    def loop_calls_and_depths(self):
        """(class name, depth of Python's stack) of each call of the task loop and of the final checks."""
        calls = []
        for loop in (run_task.Loop, run_finish.Finish):
            def advance(this, *args, _real=loop.advance):
                calls.append((type(this).__name__, len(inspect.stack(0))))
                return _real(this, *args)

            patcher = unittest.mock.patch.object(loop, "advance", advance)
            patcher.start()
            self.addCleanup(patcher.stop)
        return calls

    def test_two_hundred_consults_in_one_driver(self):
        reply, _ = self.pr_ready()
        self.behave(*self.consult() * 200, *self.passes(2), "pass", reply)
        self.drive()
        self.assertNotIn("ERROR", self.kinds(), f"{self.items()}\n{self.output[-3000:]}")
        self.assert_stopped("needs-user")
        self.assertEqual(self.items()[-1][0], "LANDING", self.items())
        self.assertEqual((self.merged(), self.jobs()), (["01", "02"], ["consult"] * 200 + ["pr"]))

    def test_every_way_into_a_loop_call_starts_it_as_high_up_the_stack_as_the_station_does(self):
        calls = self.loop_calls_and_depths()
        self.task("F1", "none")
        note = self.tmp / "note.md"
        note.write_text("steps 1-2 done\n", encoding="utf-8")
        reply, _ = self.pr_ready()
        # Task 01's Crew asks; task 02 is escalated; the final review queues the fix F1, and its re-review asks.
        self.behave(*self.consult(), *self.passes(), *ESCALATED,
                    self.fd(f"RESULT: ESCALATE HEAD {note} antigravity:g@xhigh"), *self.passes(),
                    "fix", self.fd("RESULT: FINAL_FIX F1"), *self.passes(),
                    *self.consult(), self.fd("VERDICT: PASS"), reply)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual((self.items()[-1][0], self.merged(), self.jobs()),
                         ("LANDING", ["01", "02", "F1"], ["consult", "escalate", "final-review", "consult", "pr"]),
                         self.output[-3000:])
        # The station's call, the consult's answer, the escalation's answer; the empty queue, the final review's
        # result; the queued fix, the empty queue again and the re-review's answer.
        self.assertEqual([name for name, _ in calls],
                         ["Loop", "Loop", "Loop", "Finish", "Finish", "Loop", "Finish", "Finish"])
        # Their ways there differ by a call or two. One made from inside the call before it is at least four deeper.
        depths = [depth for _, depth in calls]
        self.assertLessEqual(max(depths) - min(depths), 3, depths)


# A reference-transaction hook of the test's repo: while the hold file exists, an update of the feature branch waits,
# as a slow merge would, and then goes through or is refused, as the verdict file says.
HOLD_MERGE = """#!/bin/sh
[ "$1" = prepared ] || exit 0
grep -q ' refs/heads/feature$' || exit 0
[ -e '{hold}' ] || exit 0
: > '{held}'
while [ -e '{hold}' ]; do sleep 0.05; done
exit "$(cat '{verdict}')"
"""


class Killed(RunBase):
    """A driver killed with SIGKILL, and nothing else with it, then started again."""

    def crash_status(self):
        """What wait ends with once the killed driver's news has been delivered."""
        for _ in range(5):
            _, last, lines = self.autopilot("wait", "--wait", "1", "--batch", "0")
            if last != "RUNNING":
                return last
        self.fail(f"wait kept running: {lines}")

    def finish_process(self, proc):
        """Wait for a driver run as a process to end; its output goes to self.output, which the failures show."""
        code = proc.wait(timeout=90)
        self.output = proc.output.read_text(encoding="utf-8")
        self.assertEqual(code, 0, self.output)

    def hold_the_merge(self):
        """The merge of a reviewed task into the feature branch waits until the returned release(refused) lets it go."""
        hold, held, verdict = self.tmp / "hold", self.tmp / "held", self.tmp / "verdict"
        hooks = self.tmp / "hooks"
        hooks.mkdir()
        hook = hooks / "reference-transaction"
        hook.write_text(HOLD_MERGE.format(hold=hold, held=held, verdict=verdict), encoding="utf-8")
        hook.chmod(0o755)
        sh("git", "-C", str(self.main), "config", "core.hooksPath", str(hooks))
        hold.write_text("", encoding="utf-8")

        def release(refused):
            verdict.write_text("1\n" if refused else "0\n", encoding="utf-8")
            hold.unlink()

        return held, release

    def at_the_crew(self):
        self.behave({"do": "response", "text": "slept\n", "sleep": 60})
        return lambda: self.calls() and self.st("WORKER_PID"), lambda: None

    def at_the_gate(self):
        (self.docs / "flight-manifest.txt").write_text("FEATURE_BRANCH=feature\nVERIFY_1=sleep 3\n", encoding="utf-8")
        return lambda: (self.run_dir / "gates" / "01-1.log").exists(), lambda: None

    def before_the_merge(self, refused):
        held, release = self.hold_the_merge()

        def kill_here():
            return held.exists() and re.search(r"\[progress\] 01 stage2 VERDICT: PASS ", self.progress())

        def after_the_kill():
            self.assertEqual(self.feature(), self.base)  # not merged yet when the driver died
            release(refused)  # the orphaned git finishes its merge, or never does
            self.wait_until(lambda: refused or self.feature() != self.base, "the orphaned merge")

        return kill_here, after_the_kill

    def kill_and_finish(self, point, calls):
        """Kill the driver at point, start it again and let the run finish; calls: the workers the whole run needs."""
        kill_here, after_the_kill = point()
        reply, _ = self.pr_ready()
        closing, report = self.report_reply()
        self.behave(*self.passes(2), "pass", reply, closing)
        proc = self.drive_process()
        self.wait_until(kill_here, "the point to kill the driver at")
        orphan = self.st("WORKER_PID")
        proc.kill()
        proc.wait(timeout=10)
        after_the_kill()
        self.assertEqual(self.stopped(), ("running", ""))  # it said nothing about why it ended
        self.assertEqual(self.crash_status(), f"CRASHED {self.run_dir / 'logs' / 'driver.log'}")
        self.finish_process(self.drive_process())
        self.assert_stopped("needs-user")
        self.answer("landed", "kept")
        self.finish_process(self.drive_process())
        self.assert_stopped("done")
        self.assertEqual(self.items()[-1], ("DONE", [report]))
        if orphan:
            self.assertFalse(common._group_alive(int(orphan)), "the killed driver's worker still runs")
        log = sh("git", "-C", str(self.main), "log", "--oneline", f"{self.base}..feature").splitlines()
        self.assertEqual(len(log), 2, log)  # one commit per task: each merged once
        self.assertEqual(len(self.calls()), calls, self.progress())
        merged = self.merged()  # at most the SAY of a merge the killed driver had not said yet is missing
        self.assertTrue(merged in (["01", "02"], ["02"]), self.items())
        self.assertEqual([k for k in self.kinds() if k != "SAY"], ["LANDING", "DONE"], self.items())
        self.assertEqual(self.st("DRIVER_CRASHES"), "0")

    def test_killed_driver_resumes_and_merges_each_task_once(self):
        # 3 workers per task, the final review, the pr and report jobs; the killed Crew is one more.
        points = (("while task 01's Crew works", self.at_the_crew, 10),
                  ("while the gate runs", self.at_the_gate, 9),
                  ("before task 01's merge, which never happens", lambda: self.before_the_merge(True), 9),
                  ("before task 01's merge, which the orphaned git finishes", lambda: self.before_the_merge(False), 9))
        for n, (name, point, calls) in enumerate(points):
            with self.subTest(name):
                if n:
                    self.stop_processes()
                    self.setUp()  # a run of its own
                self.kill_and_finish(point, calls)


class Adopted(RunBase):
    """Runs 1.6.0 stopped, which the driver carries on. Each state in tests/fixtures/state-1.6.0 was recorded from a
    run of the 1.6.0 scripts; a test fills its paths from a scratch run."""

    def adopt(self, name, **more):
        """Make this 1.6.0 state the run's own, its @KEY@ placeholders filled in, and return it."""
        values = {"RUN_DIR": self.run_dir, "RELAY_DIR": self.relay, "DOCS_DIR": self.docs,
                  "DOCS_WORKTREE": self.docs_wt, "MAIN_CHECKOUT": self.main, "BASE_SHA": self.base,
                  "CATALOG": CATALOG, "AGY": self.st("AGY"), "SKILL_DIR": SKILL,
                  "ROLES_FILE": self.tmp / "roles.json", "SETUP_CATALOG": self.tmp / "setup-catalog.json", **more}
        text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
        for key, value in values.items():
            text = text.replace(f"@{key}@", json.dumps(str(value))[1:-1])
        self.assertNotRegex(text, r"@[A-Z_]+@")
        self.state.write_text(text, encoding="utf-8")
        self.assertNotIn("STATE_VERSION", self.st())
        return json.loads(text)

    def adopt_design(self, name):
        """A run in the design phase, which has no task queue yet."""
        (self.run_dir / "queue.txt").unlink()
        return self.adopt(name)

    def test_adopted_relay_is_shown_and_answered(self):
        state = self.adopt_design("relay-open")
        relay = Path(state["OPEN_RELAY"])
        relay.write_text("Which approach?\n", encoding="utf-8")
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual((self.items(), self.calls()), ([("RELAY", [str(relay)])], []), self.output)
        self.assertEqual(self.st("STATE_VERSION"), "2")
        reply, following = self.relay / "001-from-user.md", self.relay / "002-to-user.md"
        reply.write_text("Approach A\n", encoding="utf-8")
        following.write_text("And the second question?\n", encoding="utf-8")
        self.answer("reply-file", str(reply))
        self.behave(self.fd(f"RESULT: RELAY {following}", conv_id="dir_1"))
        self.drive()
        self.assert_stopped("needs-user")
        (call,) = self.calls()
        self.assertEqual(call["conversation"], "dir_1", self.output)
        self.assertIn("Approach A", call["prompt"])
        self.assertEqual((self.items()[-1], self.st("OPEN_RELAY")), (("RELAY", [str(following)]), str(following)))

    def test_a_relay_the_outbox_already_carries_is_not_shown_again(self):
        # A driver that showed the relay and was killed before it recorded the answer it handed on: nothing is shown
        # twice, and the run goes on from its step.
        state = self.adopt_design("relay-open")
        n = runbox.emit(self.run_dir, "RELAY", state["OPEN_RELAY"])
        self.set_state(DELIVERED_ANSWER=n, STEP="2 design")
        following = self.relay / "002-to-user.md"
        following.write_text("Again?\n", encoding="utf-8")
        self.behave(self.fd("RESULT: RESUMED", conv_id="dir_2"), self.fd(f"RESULT: RELAY {following}",
                                                                          conv_id="dir_2"))
        self.drive()
        self.assertEqual(self.items(), [("RELAY", [state["OPEN_RELAY"]]), ("RELAY", [str(following)])], self.output)

    def test_adopted_task_loop_continues_and_probes_the_unrecorded_pair(self):
        head = self.commit(self.impl, "work.txt")  # the Crew's commit, which 1.6.0 had not checked yet
        sh("git", "-C", str(self.main), "branch", "mission-feature", self.base)
        self.adopt("task-loop", HEAD_SHA=head, IMPL_WORKTREE=self.impl,
                   DOCS_HEAD_SHA=sh("git", "-C", str(self.docs_wt), "rev-parse", "HEAD"))
        (self.docs / "flight-manifest.txt").write_text("FEATURE_BRANCH=mission-feature\nVERIFY_1=test ! -e BROKEN\n",
                                                        encoding="utf-8")
        (self.run_dir / "queue.txt").write_text("01\n", encoding="utf-8")
        self.assertIsNone(self.st("LAUNCH_STYLE_antigravity_g_high"))
        reply, _ = self.pr_ready()
        self.behave("ok", "pass", "pass", "pass", reply)
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual(self.items()[-1][0], "LANDING", self.output)
        self.assertEqual((self.merged(), self.st("STATE_VERSION")), (["01"], "2"))
        launch, stage1, stage2 = self.calls()[:3]
        self.assertTrue(launch["prompt"].startswith("This is a launch test."), launch["prompt"])
        self.assertEqual(launch["model"], "g-high")
        self.assertEqual(self.st("LAUNCH_STYLE_antigravity_g_high"), "slug")
        self.assertIn("Check that every requirement", stage1["prompt"])
        progress = self.progress()
        steps = [progress.index(line) for line in ("probe antigravity:g@high: launch style slug works",
                                                    "01 gate exit=0", "01 stage1 reviewer dispatched",
                                                    "01 stage2 reviewer dispatched", f"01 merged {head}")]
        self.assertEqual(steps, sorted(steps), progress)

    def test_a_consult_answer_reaches_a_worker_whose_pair_had_no_recorded_launch_style(self):
        # A 1.6.0 run stopped while its Flight Director answered a Crew's question, the Crew on a pair 1.6.0 borrowed a
        # launch style for. The loop uses the answer before it comes to the launch, so a test launch made only then
        # would send a fresh Crew without it.
        meta = self.docs / "tasks" / "01.meta"
        text = meta.read_text(encoding="utf-8")
        meta.write_text(text.replace("CREW=antigravity:g@high", "CREW=antigravity:g@medium"), encoding="utf-8")
        self.set_state(LAUNCH_STYLE_antigravity_g_medium="slug")
        (self.run_dir / "queue.txt").write_text("01\n", encoding="utf-8")
        asked = []

        def clock():
            asked.append(1)  # nobody listens when the Flight Director is due to answer
            return time.time() + (10 ** 6 if len(asked) > 1 else 0)

        self.behave("ask")
        self.drive(clock=clock)
        self.assert_stopped("unattended")
        self.assertEqual(self.st("TASK_ASK_CONV_01"), "conv_1", self.output)
        self.set_state(STATE_VERSION=None, LAUNCH_STYLE_antigravity_g_medium=None)
        answer = self.tmp / "answer.md"
        answer.write_text("Use the strict reading.\n", encoding="utf-8")
        self.stop_at("finish_advance")
        self.behave(self.fd(f"RESULT: ANSWER {answer}"), "ok", "commit", "pass", "pass")
        self.drive()
        self.assert_stopped("done")
        launch, resumed = self.calls()[2:4]
        self.assertTrue(launch["prompt"].startswith("This is a launch test."), self.output)
        self.assertEqual(launch["model"], "g-medium")
        self.assertEqual(resumed["conversation"], "conv_1", self.output)
        self.assertIn("Use the strict reading.", resumed["prompt"])
        self.assertEqual(self.merged(), ["01"])

    def usage_prompt_asked(self):
        self.assert_stopped("needs-user")
        kind, (path, *words) = self.items()[-1]
        self.assertEqual((kind, words, self.st("DRIVER_PROMPT"), self.st("USAGE_RETRY_CALL")),
                         ("PROMPT", REPLIES, "usage", "director"), self.output)
        text = Path(path).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("The Flight Director hit its model's usage limit: the limit this run was "
                                        "paused on\n"), text)

    def adopt_usage_prompt(self):
        """The usage-prompt state, with the spec its send repeats."""
        state = self.adopt_design("usage-prompt")
        spec = Path(state["LAST_DIRECTOR_ARG"])
        spec.write_text("mission-control Flight Director job: lens-done\nInput: lens-1.md\n", encoding="utf-8")
        return spec

    def retry_sends(self, spec):
        """retry at the usage prompt repeats the send into the design conversation."""
        following = self.relay / "002-to-user.md"
        following.write_text("Next?\n", encoding="utf-8")
        n = len(self.calls())
        self.answer("reply-word", "retry")
        self.behave(self.fd(f"RESULT: RELAY {following}", conv_id="dir_1"))
        self.drive()
        self.assert_stopped("needs-user")
        (call,) = self.calls()[n:]
        self.assertEqual((call["prompt"], call["conversation"], call["model"]),
                         (spec.read_text(encoding="utf-8"), "dir_1", "big-high"), self.output)
        self.assertEqual((self.items()[-1], self.st("LAST_DIRECTOR_OP")), (("RELAY", [str(following)]), None))

    def test_adopted_usage_prompt_is_asked_again(self):
        spec = self.adopt_usage_prompt()
        self.drive()
        self.usage_prompt_asked()
        self.assertEqual((self.calls(), self.st("STATE_VERSION"), self.st("OPEN_USAGE_PROMPT")), ([], "2", None))
        self.retry_sends(spec)

    def test_switch_and_pause_at_the_flight_directors_usage_prompt_keep_the_call_to_ask_about_again(self):
        spec = self.adopt_usage_prompt()
        self.drive()
        for word, reason in (("pause", "paused"), ("switch", "needs-user")):
            with self.subTest(word):
                self.usage_prompt_asked()
                self.answer("reply-word", word)
                self.drive()
                self.assert_stopped(reason)
                if word == "switch":
                    self.assertEqual(self.items()[-1], ("SWITCH", []), self.output)
                self.drive()  # no pick was switched, so the same limit is asked about again
        self.usage_prompt_asked()
        self.assertEqual(self.calls(), [])
        self.retry_sends(spec)

    def test_stop_at_the_flight_directors_usage_prompt_goes_to_the_report(self):
        self.adopt_usage_prompt()
        self.drive()
        self.answer("reply-word", "stop")
        closing, report = self.report_reply()
        self.behave(closing)
        self.drive()
        self.assert_stopped("done")
        self.assertEqual((self.items()[-1], self.jobs()), (("DONE", [report]), ["report"]), self.output)

    def test_a_retry_after_a_switch_dropped_the_call_leaves_it_to_the_step(self):
        # switch.py apply with a new Flight Director pick drops the conversation and the call the prompt was about: a
        # retry then has nothing to repeat, and the step sends its job again. With no design conversation to send it
        # to, a fallback Flight Director on the new pick takes the design over first (job resume, which reads the
        # relay files): started on lens-done itself, it would take itself for one started after plan approval.
        self.adopt_usage_prompt()
        self.drive()
        self.set_state(DIRECTOR_CONVERSATION_ID=None, LAST_DIRECTOR_OP=None, LAST_DIRECTOR_ARG=None)
        self.answer("reply-word", "retry")
        following = self.relay / "002-to-user.md"
        following.write_text("Next?\n", encoding="utf-8")
        self.behave(self.fd("RESULT: RESUMED", conv_id="dir_9"), self.fd(f"RESULT: RELAY {following}", conv_id="dir_9"))
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual((self.jobs(), self.items()[-1]), (["resume", "lens-done"], ("RELAY", [str(following)])),
                         self.output)
        resumed, sent = [c for c in self.calls() if JOB.search(c["prompt"])][-2:]
        self.assertEqual((resumed["conversation"], sent["conversation"]), ("", "dir_9"))
        self.assertEqual((self.st("LAST_JOB"), self.st("FALLBACKS")), ("lens-done", "0"))

    def test_a_switch_typed_at_the_usage_prompt_carries_on_without_asking_it_again(self):
        # "capcom: switch" instead of a reply: switch.py apply drops the call with the Flight Director pick and closes
        # the prompt (switch.close_usage_prompt). The next driver must carry on as after the reply "switch", not stop
        # at the old pick's prompt.
        self.adopt_usage_prompt()
        self.drive()
        self.set_state(DIRECTOR_CONVERSATION_ID=None, LAST_DIRECTOR_OP=None, LAST_DIRECTOR_ARG=None)
        switch.close_usage_prompt(self.run_dir)
        following = self.relay / "002-to-user.md"
        following.write_text("Next?\n", encoding="utf-8")
        self.behave(self.fd("RESULT: RESUMED", conv_id="dir_9"), self.fd(f"RESULT: RELAY {following}", conv_id="dir_9"))
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual((self.jobs(), self.items()[-1]), (["resume", "lens-done"], ("RELAY", [str(following)])),
                         self.output)
        self.assertIsNone(self.st("DRIVER_PROMPT"))

    def test_a_message_sent_while_no_design_conversation_is_open_goes_after_a_fallback(self):
        # The same for job user-message, which rule 11 sends: a fresh Flight Director started on it would look for the
        # flight manifest and plan, which do not exist yet.
        self.adopt_usage_prompt()
        self.drive()
        message = self.relay / "001-from-user.md"
        message.write_text("Also cover the empty case.\n", encoding="utf-8")
        runbox.request(self.run_dir, "message", [str(message)], session="test")
        self.set_state(DIRECTOR_CONVERSATION_ID=None, LAST_DIRECTOR_OP=None, LAST_DIRECTOR_ARG=None)
        self.answer("reply-word", "retry")
        following = self.relay / "002-to-user.md"
        following.write_text("Next?\n", encoding="utf-8")
        self.behave(self.fd("RESULT: RESUMED", conv_id="dir_9"), self.fd("RESULT: NOTED", conv_id="dir_9"),
                    self.fd(f"RESULT: RELAY {following}", conv_id="dir_9"))
        self.drive()
        self.assert_stopped("needs-user")
        self.assertEqual((self.jobs(), self.items()[-1]),
                         (["resume", "user-message", "lens-done"], ("RELAY", [str(following)])), self.output)
        self.assertEqual(self.st("PENDING_MESSAGES"), "")

    def test_another_calls_usage_prompt_takes_switch_pause_and_stop_too(self):
        self.clear_styles(DIRECTOR)
        self.set_state(PHASE="design", STEP="1 probe")
        self.behave("usage", "usage", "usage")
        self.drive()
        for word, reason in (("pause", "paused"), ("switch", "needs-user")):
            with self.subTest(word):
                self.assertEqual(self.st("USAGE_RETRY_CALL"), "probe step1", self.output)
                self.answer("reply-word", word)
                self.drive()
                self.assert_stopped(reason)
                if word == "switch":
                    self.assertEqual(self.items()[-1], ("SWITCH", []))
                self.assertIsNone(self.st("OPEN_USAGE_PROMPT"))
                self.drive()  # the intake station runs the test launch again
                self.assert_stopped("needs-user")
        self.answer("reply-word", "stop")
        closing, report = self.report_reply()
        self.behave("ok", closing)  # the report runs on the pair intake never got to test-launch
        self.drive()
        self.assertEqual(self.items()[-1], ("DONE", [report]), self.output)


class ResultsNoRowTakes(test_driver_design.DesignBase):
    """A Flight Director result no row of director_result takes is a failed call: after plan approval the job is sent
    once more and then the user is asked; in the design phase a fallback takes the conversation over."""

    def setUp(self):
        super().setUp()
        self.loops = []  # the loop calls a result led to, each of which stops the driver as done
        for name in ("task_advance", "finish_advance"):
            patcher = unittest.mock.patch.object(stations, name, self.loop_call(name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def loop_call(self, name):
        def call(d, **kw):
            self.loops.append(name)
            raise driver.Stop("done")

        return call

    @staticmethod
    def fd(text, conv=""):
        return {"do": "response", "text": f"{text}\n", **({"conv_id": conv} if conv else {})}

    def send_at(self, step, job, text="x"):
        """A station that sends job at STEP step after plan approval, as the step's own code does."""
        self.set_state(PHASE="execution", STEP3_PROBED="yes")

        def station(d):
            d.state().set(STEP=step)
            stations.send_job(d, job, text)

        driver.STATIONS["go"] = station
        self.set_state(STEP="go")

    def assert_failed_twice(self, job):
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), f"{self.items()}\n{self.output}")
        kind, (path, *words) = self.items()[-1]
        self.assertEqual((kind, words, Path(path).read_text(encoding="utf-8")),
                         ("PROMPT", ["retry", "stop"], stations.FAILED_TWICE.format(job=job) + "\n"), self.output)
        self.assertEqual(len(self.calls()), 2, self.output)

    def test_a_result_no_row_takes_after_plan_approval_is_sent_once_more_and_then_asked_about(self):
        # Every result used to put JOB_RETRIES back to 0 before it was routed, so such a result was sent again for
        # ever and the user never asked.
        for step, job in (("3 setup", "baseline-failed"), ("5 4", "pr"), ("5 5", "jira-close"), ("5 7", "report")):
            with self.subTest(step=step):
                self.doCleanups()
                self.setUp()
                self.send_at(step, job)
                self.behave(*[self.fd("RESULT: COMMITTED")] * 4)
                self.drive()
                self.assert_failed_twice(job)

    def test_a_result_that_names_no_file_or_a_missing_one_is_one_no_row_takes(self):
        missing = self.tmp / "missing.md"
        there = self.tmp / "there.md"
        there.write_text("x\n", encoding="utf-8")
        rows = (("run_task consult", "consult", "RESULT: ANSWER"),
                ("run_task consult", "consult", f"RESULT: ANSWER {missing}"),
                ("run_finish review", "consult", "RESULT: ANSWER"),
                ("5 4", "pr", "RESULT: PR_READY"),
                ("5 4", "pr", f"RESULT: PR_READY {there} {missing}"),
                ("5 7", "report", "RESULT: REPORT"),
                ("5 7", "report", f"RESULT: REPORT {missing}"))
        for step, job, line in rows:
            with self.subTest(line=line, step=step):
                self.doCleanups()
                self.setUp()
                self.send_at(step, job)
                self.behave(*[self.fd(line)] * 3)
                self.drive()
                self.assert_failed_twice(job)
                self.assertEqual(self.loops, [])
                self.assertNotIn("DONE", [kind for kind, _ in self.items()])
                self.assertNotIn("LANDING", [kind for kind, _ in self.items()])

    def test_a_plan_approved_without_its_manifest_has_a_fallback_take_the_design_over(self):
        self.set_state(DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes", DIRECTOR_PAIR=DIRECTOR)
        manifest = self.st("FLIGHT_MANIFEST")  # the one the run had: not the missing one
        self.behave(self.fd(f"RESULT: PLAN_APPROVED {self.tmp / 'missing.txt'}", "dir_1"),
                    self.fd(f"RESULT: RELAY {self.relay_file()}", "dir_2"))
        self.calling(lambda d: stations.send_job(d, "plan-review-done", "/r/plan-review-1.md"))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertIn('"JOB: resume" section', self.calls()[1]["prompt"])
        self.assertEqual((self.st("PHASE"), self.st("FLIGHT_MANIFEST"), self.st("LAST_JOB")),
                         ("design", manifest, "plan-review-done"))

    def test_a_user_message_job_that_ends_in_anything_but_noted_is_a_failed_call(self):
        # It used to go to the task loop, which had asked for no result: ERROR UNEXPECTED_DIRECTOR_RESULT.
        there = self.tmp / "there.md"
        there.write_text("x\n", encoding="utf-8")
        for step in ("run_task consult", "run_finish review"):
            for line in (f"RESULT: ANSWER {there}", "RESULT: FINAL_CLEAN"):
                with self.subTest(step=step, line=line):
                    self.doCleanups()
                    self.setUp()
                    self.send_at(step, "user-message", str(there))
                    self.behave(*[self.fd(line)] * 3)
                    self.drive()
                    self.assert_failed_twice("user-message")
                    self.assertEqual(self.loops, [])

    def test_a_result_that_gets_somewhere_after_a_failure_starts_the_count_again(self):
        there = self.tmp / "there.md"
        there.write_text("x\n", encoding="utf-8")
        self.send_at("run_task consult", "consult")
        self.behave(self.fd("RESULT: ANSWER"), self.fd(f"RESULT: ANSWER {there}"))
        self.drive()
        self.assertEqual((self.loops, self.st("JOB_RETRIES"), len(self.calls())), (["task_advance"], "0", 2),
                         self.output)

    def test_a_saved_result_routed_by_a_new_driver_closes_the_relay_and_the_retries(self):
        there = self.tmp / "there.md"
        there.write_text("x\n", encoding="utf-8")
        saved = self.run_dir / "results" / "director-1.md"
        saved.parent.mkdir(exist_ok=True)
        saved.write_text(f"RESULT: ANSWER {there}\n", encoding="utf-8")
        self.set_state(PHASE="execution", STEP="run_task consult", LAST_JOB="consult", JOB_RETRIES="1",
                       OPEN_RELAY=str(self.relay_file()), LAST_DIRECTOR_RESULT=f"RESULT {saved}")
        runbox.emit(self.run_dir, "RELAY", self.st("OPEN_RELAY"))
        self.set_state(DELIVERED_ANSWER=self.outbox()[-1]["n"])
        self.drive()
        self.assertEqual((self.loops, self.st("JOB_RETRIES"), self.st("OPEN_RELAY")), (["task_advance"], "0", None),
                         self.output)


class SetUpFailuresCountedOnce(test_driver_design.DesignBase):
    """A set-up job held back before its worker started leaves its failure recorded: the next start sends the same job
    again and does not run the check again, which would count the same failure twice."""

    def setUp(self):
        super().setUp()
        self.task_loop = []

        def task_loop(d):
            self.task_loop.append(d.state().get("STEP"))
            raise driver.Stop("done")

        driver.STATIONS["run_task"] = task_loop  # DriverBase puts the table back

    fixed = test_driver_design.SetUp.fixed

    def unattended(self):
        """A driver that nobody listens to: the first worker it is to start is held back (Halt unattended)."""
        self.drive(clock=lambda: time.time() + 10 ** 6)
        self.assertEqual((self.stopped(), self.calls()), (("stopped", "unattended"), []), self.output)

    def jobs(self):
        return [m.group(1) for m in (re.search(r'"JOB: ([a-z0-9-]+)" section', c["prompt"]) for c in self.calls())
                if m]

    def test_a_held_back_baseline_failed_job_is_sent_again_and_counted_once(self):
        manifest = self.commit_plan(VERIFY_1="false")
        self.set_state(PHASE="execution", STEP="3 setup", FLIGHT_MANIFEST=str(manifest))
        self.unattended()
        (log,) = (self.run_dir / "gates").glob("baseline-*.log")
        self.assertEqual(self.st("BASELINE_FAILS"), "1")
        self.behave(self.fixed(manifest, "FLIGHT_MANIFEST_FIXED", VERIFY_1="true"))
        self.drive()
        self.assertEqual((self.task_loop, self.jobs()), (["run_task start"], ["baseline-failed"]), self.output)
        self.assertIn(f"Input: {log}", self.calls()[0]["prompt"])
        self.assertEqual((self.st("BASELINE_FAILS"), self.st("BASELINE_PENDING"), self.st("BASELINE_OK")),
                         ("1", None, "yes"))
        self.assertEqual(len(list((self.run_dir / "gates").glob("baseline-*.log"))), 2)  # the first, and the fixed

    def test_a_held_back_fix_meta_job_is_sent_again_and_counted_once(self):
        manifest = self.commit_plan(GROUND_CREW_PAIR="antigravity:nosuch@high")
        self.set_state(PHASE="execution", STEP="3 setup", FLIGHT_MANIFEST=str(manifest))
        self.unattended()
        validate = self.run_dir / "validate-1.txt"
        self.assertEqual(self.st("META_FAILS"), "1")
        self.behave(self.fixed(manifest, "META_FIXED", GROUND_CREW_PAIR=GROUND))
        self.drive()
        self.assertEqual((self.task_loop, self.jobs()), (["run_task start"], ["fix-meta"]), self.output)
        self.assertIn(f"Input: {validate}", self.calls()[0]["prompt"])
        self.assertEqual((self.st("META_FAILS"), self.st("META_PENDING")), ("0", None))
        self.assertFalse((self.run_dir / "validate-3.txt").exists())  # validated once before the fix, once after


class UsageSteps(RunBase):
    def test_a_resumed_workers_limit_counts_against_the_same_step(self):
        # A resumed worker's label ends in -resume (an interrupted Crew round) or -resumed (a design Flight Director's
        # resumed spec): counted as a step of its own, each such limit started the automatic retries again.
        r = common.Run(self.state)
        for label, step in (("01-implement", "01-implement"), ("01-implement-resume", "01-implement"),
                            ("01-fix-1", "01-fix"), ("01-fix-1-resume", "01-fix"),
                            ("director-lens-done-2", "director-lens-done"),
                            ("director-lens-done-2-resumed", "director-lens-done"), ("01-s1-3", "01-s1")):
            with self.subTest(label):
                r.set(USAGE_STEP=label)
                self.assertEqual(stations._usage_step(common.Run(self.state)), step)
        self.set_state(USAGE_STEP="01-implement-resume", USAGE_LAST_STEP="01-implement", USAGE_AUTO_RETRIES=2,
                       USAGE_RESET="")
        with self.assertRaises(driver.Stop):
            stations.usage(driver.Driver(self.state), "A worker", "5-hour limit", retry="task")
        self.assertEqual((self.st("USAGE_AUTO_RETRIES"), self.st("USAGE_LAST_STEP")), ("2", "01-implement"))

    def test_a_step_that_settles_without_a_limit_forgets_the_limit_that_came_before(self):
        # run_task.interrupted_why reads USAGE_STEP first: kept, a round paused long after an earlier limit of the same
        # round would be said to have stopped for that limit.
        d = driver.Driver(self.state)
        self.set_state(USAGE_STEP="01-implement")
        d.settled(limited=True)
        self.assertEqual(self.st("USAGE_STEP"), "01-implement")
        d.settled()
        self.assertIsNone(self.st("USAGE_STEP"))

    def test_the_retry_of_a_limited_step_forgets_the_limit_as_it_starts(self):
        # Once the retry's worker starts, the limit no longer stopped the round: a retry paused or killed mid-run, before
        # its step settles, must be described by that, not by the limit before it. A worker that is not the retry
        # (held back, or another step's) leaves it.
        for how, state, retry_asked, forgotten in (("the driver's own retry", {"LIMIT_RETRY": "launch"}, False, True),
                                                   ("the user's retry", {}, True, True),
                                                   ("another worker", {}, False, False)):
            with self.subTest(how):
                self.set_state(**{"USAGE_STEP": "01-implement", "LIMIT_RETRY": None, **state})
                d = driver.Driver(self.state)
                d.retry_asked = retry_asked
                d.launch_decision("01-implement-resume")
                self.assertEqual(self.st().get("USAGE_STEP"), None if forgotten else "01-implement")

    def test_a_pause_or_switch_at_a_loops_usage_prompt_keeps_the_limit_as_the_reason(self):
        # The step did not finish: the round the limit stopped is still to be told it stopped for that limit.
        for word, status in (("pause", "PAUSED"), ("switch", "SWITCH")):
            with self.subTest(word):
                self.set_state(USAGE_STEP="01-implement", STEP="run_task start")
                prompt = self.tmp / "prompt.md"
                prompt.write_text("x\n", encoding="utf-8")
                with self.assertRaises(driver.Stop):
                    stations.route(driver.Driver(self.state), "task", 0, f"{status} {prompt}")
                self.assertEqual(self.st("USAGE_STEP"), "01-implement")

    def test_the_usage_prompt_with_a_reset_time_says_what_wait_does(self):
        resets = int(time.time()) + 10 ** 6
        self.set_state(USAGE_RESET=str(resets), USAGE_STEP="01-implement")
        with self.assertRaises(driver.Stop):
            stations.usage(driver.Driver(self.state), "A worker", "5-hour limit", retry="task")
        kind, (path, *words) = self.items()[-1]
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(resets))
        self.assertEqual(words, ["retry", "wait", "switch", "pause", "stop"])
        self.assertTrue(Path(path).read_text(encoding="utf-8").endswith(
            f'\nThe limit resets at {when}. Reply "wait" to wait until then and retry.\n'), path)


class APause(RunBase):
    PAUSED = 'Paused. Say "capcom: switch" to change the picks, or "continue my mission run for demo" to carry on.'

    def test_pause_at_a_usage_prompt_is_confirmed(self):
        # The driver then stops as paused, which wait reports as IDLE, on which the session does nothing: the note is
        # all the user is told.
        for retry, line in (("director", None), ("probe step1", None), ("task", "PAUSED")):
            with self.subTest(retry):
                n = len(self.outbox())
                self.set_state(USAGE_RETRY_CALL=retry, STEP="run_task start")
                prompt = self.tmp / "prompt.md"
                prompt.write_text("x\n", encoding="utf-8")
                d = driver.Driver(self.state)
                with self.assertRaises(driver.Stop) as stop:
                    if line:
                        stations.route(d, "task", 0, f"{line} {prompt}")
                    else:
                        stations._usage_answered(d, "pause")
                self.assertEqual((stop.exception.reason, self.items()[n:]), ("paused", [("SAY", [self.PAUSED])]))
                rc, last, lines = self.autopilot("wait", "--batch", "0")
                self.assertIn(self.PAUSED, lines)


class ACrashedDriverAskedToStop(DriverBase):
    def test_a_stop_asked_for_after_two_crashes_goes_to_the_report_without_asking(self):
        self.set_state(STEP="done", DRIVER_CRASHES=1)
        runbox.write_driver(self.run_dir, pid=1, state="running")
        runbox.request(self.run_dir, "stop", session="test")
        self.drive()
        self.assertEqual((self.trace(), self.stopped()), (["report"], ("stopped", "done")), self.output)
        self.assertNotIn("PROMPT", [item["kind"] for item in self.outbox()])


class RouteCompleteness(unittest.TestCase):
    def test_every_status_of_every_loop_has_a_route(self):
        # With Task 09's test, which covers run_director.py, run_design.py and probe.py, this covers every script the
        # driver calls (AC-4).
        status = test_driver_design.RouteCompleteness.STATUS
        for source, module in (("task", run_task), ("finish", run_finish)):
            words = status.findall(module.__doc__)
            with self.subTest(source=source):
                self.assertIn("PROMPT", words, "no status lines found in the docstring")
                self.assertEqual([w for w in words if (source, w) not in stations.ROUTES], [])


class Unrouted(RunBase):
    def test_a_loop_status_with_no_route_is_an_error(self):
        for source in ("task", "finish"):
            with self.subTest(source=source):
                with self.assertRaises(driver.Stop) as stop:
                    stations.route(driver.Driver(self.state), source, 0, "WHATEVER x")
                self.assertEqual((stop.exception.reason, self.items()[-1]),
                                 ("error", ("ERROR", [f"UNROUTED {source} WHATEVER x"])))


if __name__ == "__main__":
    unittest.main()
