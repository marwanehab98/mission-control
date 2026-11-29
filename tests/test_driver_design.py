"""Tests for scripts/stations.py: the driver's routes for the Flight Director, the test launches, the design phase and
the set-up of execution. Each drives a run in this process (DriverBase.drive) against the fake CLI, or calls a route
directly. Run: bash tests/run_all.sh"""
import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import unittest
import unittest.mock
from pathlib import Path

from driver_helpers import SCRIPTS, DriverBase
from helpers import sh

sys.path.insert(0, str(SCRIPTS))
import autopilot  # noqa: E402
import common  # noqa: E402
import driver  # noqa: E402
import runbox  # noqa: E402
import stations  # noqa: E402
from run_director import quote_path  # noqa: E402

DIRECTOR = "antigravity:big@high"
GROUND = "antigravity:small@high"


class DesignBase(DriverBase):
    """A run in the design phase, with every value the Flight Director's start spec names."""

    def setUp(self):
        super().setUp()
        self.set_state(PHASE="design", STEP="2 design", TOPIC="demo", DATE="2026-11-28", REQUIREMENTS_SOURCE="written",
                       JIRA_KEY="none", REQUIREMENTS_FILE="none", MISSION_NOTES="none", SAFETY_REQUESTED="no",
                       REPOS="none", DEFAULT_BRANCH="main", BASE_BRANCH="main", START_SHA=self.base,
                       START_HOW="branch", GROUND_CREW_PAIR=GROUND)
        self.relay = self.run_dir / "relay"
        self.routed = []

    def driver(self):
        return driver.Driver(self.state)

    def calling(self, body, stop=True):
        """A station that runs body(driver) once, then stops the driver as done (stop), or returns to it."""
        def station(d):
            body(d)
            if stop:
                raise driver.Stop("done")

        driver.STATIONS["go"] = station
        self.set_state(STEP="go")

    def catch_results(self):
        """director_result records the saved file it was given and stops the driver as done."""
        def caught(d, saved):
            self.routed.append(Path(saved).read_text(encoding="utf-8").splitlines()[0])
            raise driver.Stop("done")

        patcher = unittest.mock.patch.object(stations, "director_result", caught)
        patcher.start()
        self.addCleanup(patcher.stop)

    def relay_file(self, name="001-to-user.md", text="Pick an approach.\n"):
        path = self.relay / name
        path.write_text(text, encoding="utf-8")
        return path

    def mission_log(self):
        log = self.run_dir / "mission-log.md"
        return log.read_text(encoding="utf-8") if log.exists() else ""


class DirectorCall(DesignBase):
    def test_relay_stops_and_a_reply_resumes_the_conversation(self):
        self.catch_results()
        relay = self.relay_file()
        self.behave({"do": "response", "text": f"RESULT: RELAY {relay}\nWaiting on the user.", "conv_id": "dir_1"},
                    {"do": "response", "text": "RESULT: COMMITTED\n", "conv_id": "dir_1"})
        self.calling(lambda d: stations.send_job(d, "start", "none"))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual(self.items(), [("RELAY", [str(relay)])])
        self.assertEqual((self.st("OPEN_RELAY"), self.st("WAITING_ON")), (str(relay), "user"))
        self.assertTrue(self.mission_log().rstrip().endswith(f"Flight Director job start ({DIRECTOR})"),
                        self.mission_log())
        reply = self.relay_file("001-from-user.md", "Approach A\n")
        runbox.request(self.run_dir, "reply-file", [str(reply)], session="test", answers=self.outbox()[0]["n"])
        self.drive()
        self.assertEqual(self.routed, ["RESULT: COMMITTED"], self.output)
        second = self.calls()[1]
        self.assertEqual(second["conversation"], "dir_1")
        self.assertIn("Approach A", second["prompt"])
        self.assertIsNone(self.st("OPEN_RELAY"))
        self.assertIsNone(self.st("LAST_DIRECTOR_RESULT"))

    def test_a_relay_path_with_a_space_survives(self):
        spaced = self.tmp / "a b" / "run"
        spaced.parent.mkdir()
        old = str(self.run_dir)
        shutil.move(old, spaced)
        self.run_dir, self.state, self.relay = spaced, spaced / "state.json", spaced / "relay"
        s = {k: v.replace(old, str(spaced)) if isinstance(v, str) else v for k, v in self.st().items()}
        self.state.write_text(json.dumps(s), encoding="utf-8")
        relay = self.relay_file()
        self.behave({"do": "response", "text": f'RESULT: RELAY "{relay}"\n', "conv_id": "dir_1"})
        self.calling(lambda d: stations.send_job(d, "start", "none"))
        self.drive()
        self.assertEqual(self.items(), [("RELAY", [str(relay)])], self.output)
        rc, last, lines = self.autopilot("wait")
        self.assertEqual(last, f'RELAY "{relay}"', lines)

    def test_notify_is_emitted_and_acknowledged_without_stopping(self):
        self.catch_results()
        notice = self.relay_file("notify-001.md", "Starting the review.\n")
        self.behave({"do": "response", "text": f"RESULT: NOTIFY {notice}\n", "conv_id": "dir_2"},
                    {"do": "response", "text": "RESULT: COMMITTED\n", "conv_id": "dir_2"})
        self.calling(lambda d: stations.send_job(d, "start", "none"))
        self.drive()
        self.assertEqual(self.items(), [("NOTIFY", [str(notice)])], self.output)
        self.assertEqual(self.routed, ["RESULT: COMMITTED"])
        self.assertIn("SHOWN.", self.calls()[1]["prompt"])
        self.assertEqual(self.calls()[1]["conversation"], "dir_2")
        self.assertEqual(notice.read_text(encoding="utf-8"), "Starting the review.\n")

    def test_error_line_stops_with_error(self):
        for code, line, emitted in ((2, "ERROR MISSING_FILE /r/spec.txt", "MISSING_FILE /r/spec.txt"),
                                    (64, "bad usage: give --job with --input, or --spec",
                                     "BAD_USAGE director: bad usage: give --job with --input, or --spec")):
            with self.subTest(line=line):
                n = len(self.outbox())
                with self.assertRaises(driver.Stop) as stop:
                    stations.route(self.driver(), "director", code, line)
                self.assertEqual(stop.exception.reason, "error")
                self.assertEqual(self.items()[n:], [("ERROR", [emitted])])

    def test_unknown_status_is_unrouted(self):
        with self.assertRaises(driver.Stop) as stop:
            stations.route(self.driver(), "director", 0, "WHATEVER x")
        self.assertEqual(stop.exception.reason, "error")
        self.assertEqual(self.items(), [("ERROR", ["UNROUTED director WHATEVER x"])])

    def test_job_pairs_after_plan_approval(self):
        own = ("consult", "escalate", "final-review", "verification-failed", "drift-done", "baseline-failed",
               "user-message")
        ground = ("fix-meta", "pr", "jira-close", "report")
        for probed in ("yes", None):
            for job in own + ground:
                with self.subTest(job=job, probed=probed):
                    self.set_state(PHASE="execution", STEP3_PROBED=probed)
                    want = GROUND if job in ground and probed else DIRECTOR
                    self.assertEqual(stations.job_pair(self.driver().state(), job), want)
                    self.set_state(PHASE="design")
                    self.assertEqual(stations.job_pair(self.driver().state(), job), DIRECTOR)

    def test_a_job_after_plan_approval_starts_a_fresh_flight_director_on_its_pair(self):
        self.catch_results()
        self.set_state(PHASE="execution", STEP3_PROBED="yes", DIRECTOR_CONVERSATION_ID="dir_old")
        self.behave({"do": "response", "text": "RESULT: META_FIXED\n", "conv_id": "dir_3"})
        self.calling(lambda d: stations.send_job(d, "fix-meta", "/r/validate-1.txt"))
        self.drive()
        call = self.calls()[0]
        # The slug launch style the fixture records names the model and effort together.
        self.assertEqual((call["model"], call["conversation"]), ("small-high", ""), self.output)
        self.assertIsNone(self.st("DIRECTOR_CONVERSATION_ID"))
        self.assertTrue(self.mission_log().rstrip().endswith(f"Flight Director job fix-meta ({GROUND})"))

    def test_a_reply_and_an_acknowledgement_use_the_pair_of_the_last_job(self):
        self.catch_results()
        self.set_state(PHASE="execution", STEP3_PROBED="yes", LAST_JOB="pr", DIRECTOR_CONVERSATION_ID="dir_4")
        self.behave({"do": "response", "text": "RESULT: PR_READY x\n", "conv_id": "dir_4"})
        self.calling(lambda d: stations.director(d, "notify-ack"))
        self.drive()
        self.assertEqual(self.calls()[0]["model"], "small-high", self.output)

    def test_a_usage_limit_asks_and_records_the_call_to_repeat(self):
        self.behave("usage")
        self.calling(lambda d: stations.send_job(d, "start", "none"))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        (kind, args), = self.items()
        self.assertEqual((kind, args[1:]), ("PROMPT", ["retry", "switch", "pause", "stop"]))
        text = Path(args[0]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("The Flight Director hit its model's usage limit: "), text)
        spec = self.st("LAST_DIRECTOR_SPEC")
        self.assertEqual((self.st("USAGE_RETRY_CALL"), self.st("LAST_DIRECTOR_OP"), self.st("LAST_DIRECTOR_ARG"),
                          self.st("DRIVER_PROMPT")), ("director", "start", spec, "usage"))
        # The retry repeats the same start, with the spec it built, kept open in the design phase.
        self.catch_results()
        self.behave({"do": "response", "text": "RESULT: COMMITTED\n", "conv_id": "dir_5"})
        with self.assertRaises(driver.Stop):
            stations.repeat_call(self.driver(), self.st("USAGE_RETRY_CALL"))
        self.assertEqual(self.routed, ["RESULT: COMMITTED"])
        self.assertEqual(self.st("DIRECTOR_CONVERSATION_ID"), "dir_5")
        self.assertEqual(len(list((self.run_dir / "specs").glob("director-start-*.txt"))), 1)
        self.assertIsNone(self.st("LAST_DIRECTOR_OP"))



class Intake(DesignBase):
    def setUp(self):
        super().setUp()
        self.set_state(STEP="1 probe")
        self.catch_results()

    def start_spec(self):
        """The prompt the Flight Director was started with: its start spec."""
        return self.calls()[-1]["prompt"]

    def test_intake_probes_then_starts_the_first_job(self):
        self.clear_styles()
        self.behave("ok", "ok", "ok", {"do": "response", "text": "RESULT: COMMITTED\n", "conv_id": "dir_1"})
        self.drive()
        self.assertEqual(self.routed, ["RESULT: COMMITTED"], self.output)
        # The step1 set: the Flight Director, Range Safety and the Crew (the same pair here), and the Crew at its top.
        probes = [(c["model"], c["effort"]) for c in self.calls()[:-1]]
        self.assertEqual(probes, [("big-high", ""), ("g-high", ""), ("g-xhigh", "")])
        self.assertIn("JOB: start", self.start_spec())
        self.assertIn("Input: none", self.start_spec())
        self.assertEqual(self.calls()[-1]["model"], "big-high")
        self.assertEqual((self.st("STEP"), self.st("DIRECTOR_CONVERSATION_ID")), ("2 design", "dir_1"))
        self.assertEqual(self.st("LAUNCH_STYLE_antigravity_big_high"), "slug")

    def test_first_job_can_be_prepare_plan(self):
        self.set_state(FIRST_JOB="prepare-plan", FIRST_JOB_INPUT="/r/the plan.md")
        self.behave({"do": "response", "text": "RESULT: COMMITTED\n", "conv_id": "dir_1"})
        self.drive()
        self.assertEqual(len(self.calls()), 1, self.output)
        self.assertIn("JOB: prepare-plan", self.start_spec())
        self.assertIn("Input: /r/the plan.md", self.start_spec())
        self.assertEqual((self.st("LAST_JOB"), self.st("LAST_JOB_INPUT")), ("prepare-plan", "/r/the plan.md"))

    def test_failed_test_launch_is_fatal(self):
        self.clear_styles(DIRECTOR)
        self.behave("fail", "fail")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "fatal"), self.output)
        (kind, (path,)), = self.items()
        self.assertEqual(kind, "FATAL")
        failure = (self.run_dir / "results" / "probe-antigravity_big_high.md").read_text(encoding="utf-8")
        text = Path(path).read_text(encoding="utf-8")
        self.assertTrue(text.startswith(failure), text)
        self.assertTrue(text.rstrip().endswith(f"The test launch of {DIRECTOR} failed, so the run stops here."), text)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.st("STEP"), "1 probe")

    def test_not_probed_is_answered_with_a_test_launch(self):
        # The Flight Director's pair has no recorded launch style: the call stops with ERROR NOT_PROBED before any
        # worker starts, as a run adopted from 1.6.0 that borrowed a style would.
        self.set_state(STEP="2 design")
        self.clear_styles(DIRECTOR)
        self.calling(lambda d: stations.send_job(d, "start", "none"))
        self.behave("ok", {"do": "response", "text": "RESULT: COMMITTED\n", "conv_id": "dir_1"})
        self.drive()
        self.assertEqual(self.routed, ["RESULT: COMMITTED"], self.output)
        self.assertEqual(len(self.calls()), 2)
        self.assertIn("This is a launch test.", self.calls()[0]["prompt"])
        self.assertEqual(self.st("LAUNCH_STYLE_antigravity_big_high"), "slug")
        self.assertEqual(self.st("PROBE_SET"), "pair")

    def test_a_failed_test_launch_of_an_unprobed_pair_is_fatal(self):
        self.clear_styles(DIRECTOR)
        self.calling(lambda d: stations.send_job(d, "start", "none"))
        self.behave("fail", "fail")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "fatal"), self.output)
        self.assertEqual([kind for kind, _ in self.items()], ["FATAL"])
        self.assertEqual(self.routed, [])



class DesignLoop(DesignBase):
    def setUp(self):
        super().setUp()
        self.concepts = self.tmp / "concepts.md"
        self.concepts.write_text("concepts\n", encoding="utf-8")
        self.set_state(DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes")

    def reply(self, text, conv="dir_1"):
        return {"do": "response", "text": text, "conv_id": conv}

    def stop_with_a_relay(self, conv="dir_1"):
        """The Flight Director's reply that ends the test's drive: a relay, which stops the driver."""
        return self.reply(f"RESULT: RELAY {self.relay_file()}\n", conv)

    def jobs(self):
        """The first line of every prompt the Flight Director was sent after its start, and the conversation."""
        return [(c["prompt"].splitlines()[0], c["conversation"]) for c in self.calls()
                if c["prompt"].startswith("mission-control Flight Director job")]

    def test_need_runs_the_design_worker_and_sends_the_done_job(self):
        self.behave(self.reply(f"RESULT: NEED lens {self.concepts}\n"), "write-output", self.stop_with_a_relay())
        self.calling(lambda d: stations.director(d, "start", job="start", input="none", keep_open=True))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        lens = self.calls()[1]
        self.assertEqual((lens["model"], lens["conversation"]), ("g-high", ""))
        out = self.run_dir / "lens-1.md"
        self.assertEqual(self.jobs(), [("mission-control Flight Director job: lens-done", "dir_1")])
        self.assertEqual((self.st("LAST_JOB"), self.st("LAST_JOB_INPUT")), ("lens-done", str(out)))
        self.assertEqual([kind for kind, _ in self.items()], ["RELAY"])

    def test_consult_round_trip(self):
        answer = self.tmp / "answer.md"
        answer.write_text("Use the strict reading.\n", encoding="utf-8")
        # The resumed worker is sent only the answer, so the fake is told where its output goes.
        self.behave(self.reply(f"RESULT: NEED lens {self.concepts}\n"), "ask",
                    self.reply(f"RESULT: ANSWER {answer}\n"),
                    {"do": "response", "text": "written\n", "edit": str(self.run_dir / "lens-1.md")},
                    self.stop_with_a_relay())
        self.calling(lambda d: stations.director(d, "start", job="start", input="none", keep_open=True))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        ask = next((self.run_dir / "asks").glob("design-*.md"))
        self.assertEqual(self.jobs(), [("mission-control Flight Director job: consult", "dir_1"),
                                       ("mission-control Flight Director job: lens-done", "dir_1")])
        self.assertIn(f"Input: {ask}", self.calls()[2]["prompt"])
        resumed = self.calls()[3]
        self.assertEqual(resumed["conversation"], "conv_2")
        self.assertIn("Use the strict reading.", resumed["prompt"])
        self.assertEqual((self.st("LAST_JOB"), self.st("LAST_JOB_INPUT")),
                         ("lens-done", str(self.run_dir / "lens-1.md")))

    def test_user_message_noted_sets_docs_moved(self):
        message = self.relay_file("002-from-user.md", "Also cover the empty case.\n")
        later = self.relay_file("003-from-user.md", "And the long one.\n")
        self.set_state(PENDING_MESSAGES=driver.join_messages([message, later]))
        self.behave(self.reply("RESULT: NOTED\n"))
        stations.send_job(self.driver(), "user-message", str(message))  # not driven: rule 11 would send it by itself
        self.assertEqual(driver.pending_messages(self.st()), [str(later)])
        self.assertEqual(self.st("DOCS_MOVED"), "yes")
        # The next design call is told the docs moved: the job committed in the docs worktree.
        (self.docs_wt / "noted.md").write_text("noted\n", encoding="utf-8")
        sh("git", "-C", str(self.docs_wt), "add", "noted.md")
        sh("git", "-C", str(self.docs_wt), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "noted")
        head = sh("git", "-C", str(self.docs_wt), "rev-parse", "HEAD")
        self.set_state(STEP="run_design job", DESIGN_PHASE="job", DESIGN_LINE=f"DIRECTOR_JOB lens-done {self.concepts}",
                       DOCS_HEAD=self.base, PENDING_MESSAGES=None)
        self.behave(self.stop_with_a_relay())
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual((self.st("DOCS_HEAD"), self.st("DOCS_MOVED")), (head, None))
        self.assertEqual(self.jobs()[-1], ("mission-control Flight Director job: lens-done", "dir_1"))

    def test_flight_director_lost_starts_a_fallback_and_resends_the_job(self):
        w = json.loads(self.world.read_text())
        w["expired_conversations"] = ["dir_1"]
        self.world.write_text(json.dumps(w))
        self.behave(self.reply("RESULT: RESUMED\n", "dir_2"), self.stop_with_a_relay("dir_2"))
        self.calling(lambda d: stations.send_job(d, "lens-done", "/r/lens-1.md"))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        lost, fallback, again = self.calls()
        self.assertEqual(lost["conversation"], "dir_1")
        self.assertIn("JOB: resume", fallback["prompt"])
        self.assertEqual(fallback["conversation"], "")
        self.assertEqual(again["conversation"], "dir_2")
        self.assertIn("Input: /r/lens-1.md", again["prompt"])
        self.assertEqual((self.st("LAST_JOB"), self.st("DIRECTOR_CONVERSATION_ID")), ("lens-done", "dir_2"))

    def test_a_design_step_without_a_saved_result_starts_a_fallback(self):
        self.set_state(STEP="2 design", LAST_JOB="lens-done", LAST_JOB_INPUT="/r/lens-1.md")
        self.behave(self.reply("RESULT: RESUMED\n", "dir_2"), self.stop_with_a_relay("dir_2"))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertIn("JOB: resume", self.calls()[0]["prompt"])
        self.assertEqual(self.jobs(), [("mission-control Flight Director job: lens-done", "dir_2")])

    def test_a_saved_result_is_routed_at_the_next_start(self):
        saved = self.run_dir / "results" / "director-1.md"
        saved.write_text(f"RESULT: NEED lens {self.concepts}\n", encoding="utf-8")
        self.set_state(STEP="2 design", LAST_DIRECTOR_RESULT=f"RESULT {saved}")
        self.behave("write-output", self.stop_with_a_relay())
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual(self.jobs(), [("mission-control Flight Director job: lens-done", "dir_1")])

    def test_a_saved_notice_is_shown_once_and_acknowledged_at_the_next_start(self):
        notice = self.relay_file("notify-001.md", "Starting.\n")
        saved = self.run_dir / "results" / "director-1.md"
        saved.write_text(f"RESULT: NOTIFY {notice}\n", encoding="utf-8")
        for shown_before in (False, True):
            with self.subTest(shown_before=shown_before):
                n = len(self.outbox())
                if shown_before:
                    runbox.emit(self.run_dir, "NOTIFY", str(notice))
                self.set_state(STEP="2 design",
                               LAST_DIRECTOR_RESULT=f"NOTIFY {quote_path(str(notice))} {saved}")
                self.behave(self.stop_with_a_relay())
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
                self.assertEqual([kind for kind, _ in self.items()[n:]], ["NOTIFY", "RELAY"])
                self.assertIn("SHOWN.", self.calls()[-1]["prompt"])
                self.set_state(DELIVERED_ANSWER=self.outbox()[-1]["n"])  # the relay is answered elsewhere

    def test_two_failures_after_plan_approval_ask(self):
        self.set_state(PHASE="execution", STEP3_PROBED="yes")
        self.behave("ok", "ok")  # no RESULT line: a failed Flight Director, twice
        self.calling(lambda d: stations.send_job(d, "escalate", "/r/esc.md"))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        (kind, (path, *words)), = self.items()
        self.assertEqual((kind, words), ("PROMPT", ["retry", "stop"]))
        self.assertEqual(Path(path).read_text(encoding="utf-8"),
                         'The Flight Director failed twice on job escalate. Reply "retry" to try again, or "stop" to '
                         'stop the run.\n')
        self.assertEqual(len(self.calls()), 2)
        self.answer("reply-word", "retry")
        self.behave(self.stop_with_a_relay("dir_9"))
        self.drive()
        self.assertEqual(len(self.calls()), 3, self.output)
        self.assertIn("JOB: escalate", self.calls()[2]["prompt"])
        self.assertEqual((self.st("JOB_RETRIES"), self.items()[-1][0]), ("0", "RELAY"))

    def test_stop_at_the_failed_twice_prompt_asks_for_the_report(self):
        self.set_state(PHASE="execution")
        self.behave("ok", "ok")
        self.calling(lambda d: stations.send_job(d, "escalate", "/r/esc.md"))
        self.drive()
        self.answer("reply-word", "stop")
        self.drive()
        self.assertTrue((self.run_dir / "reported").exists(), self.output)  # the test seam's report station ran
        self.assertEqual(len(self.calls()), 2)



class InterruptedDirector(DesignBase):
    """The design phase's Flight Director after an interruption (STEP 2 design with no saved result), and what takes
    its place once it is lost."""

    LOST_THRICE = ('The Flight Director was lost three times in a row. Reply "retry" to start another, or "stop" to '
                   'end the run.')

    def fd(self, text, conv="dir_1"):
        return {"do": "response", "text": text + "\n", "conv_id": conv}

    def interrupted(self, **state):
        """What a driver killed while job lens-done was open leaves behind."""
        self.set_state(**{"STEP": "2 design", "LAST_JOB": "lens-done", "LAST_JOB_INPUT": "/r/lens-1.md",
                          "DIRECTOR_CONVERSATION_ID": "dir_1", "DIRECTOR_KEEP_OPEN": "yes",
                          "DIRECTOR_PAIR": DIRECTOR, **state})

    def expire(self, conv):
        world = json.loads(self.world.read_text(encoding="utf-8"))
        world["expired_conversations"] = [conv]
        self.world.write_text(json.dumps(world), encoding="utf-8")

    def made(self):
        """Each call as (what it was, the conversation it resumed): "resumed", "reply", or the job its prompt gave."""
        found = []
        for call in self.calls():
            prompt = call["prompt"]
            job = re.search(r"""(?:starting with that file's "JOB: |Flight Director job: )([a-z-]+)""", prompt)
            if prompt.startswith("You were interrupted"):
                what = "resumed"
            elif prompt.startswith("User reply"):
                what = "reply"
            else:
                what = job.group(1) if job else prompt
            found.append((what, call["conversation"]))
        return found

    def run_to_a_relay(self, conv="dir_1", *before):
        self.behave(*before, self.fd(f"RESULT: RELAY {self.relay_file('009-to-user.md')}", conv))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)

    def test_a_reply_a_driver_was_stopped_delivering_is_delivered_again(self):
        # The Flight Director had not answered the reply when its driver was paused or killed: the next driver must
        # send the reply again, not take the relay as answered and resume the job without it.
        for n, how in enumerate(("paused", "killed")):
            with self.subTest(how):
                if n:
                    self.doCleanups()
                    self.setUp()
                relay = self.relay_file()
                self.interrupted(OPEN_RELAY=str(relay))
                runbox.emit(self.run_dir, "RELAY", str(relay))
                self.answer("reply-file", str(self.relay_file("001-from-user.md", "Approach A\n")))
                self.behave({"do": "script", "session_id": "dir_1", "steps": [
                    {"event": {"event": "init", "conversation_id": "dir_1", "init": {}}}, {"sleep": 60}]})
                proc = self.drive_process()
                self.wait_until(lambda: "init conv=dir_1\n" in self.progress(), "the reply's worker")
                time.sleep(0.2)
                proc.terminate() if how == "paused" else proc.kill()
                proc.wait(timeout=20)
                self.run_to_a_relay("dir_1")
                self.assertEqual(self.made(), [("reply", "dir_1"), ("reply", "dir_1")], self.output)
                self.assertIn("Approach A", self.calls()[1]["prompt"])

    def test_a_retried_reply_a_driver_was_stopped_making_is_made_again(self):
        # The reply met a usage limit and the user replied "retry": the relay counts as answered, so only the recorded
        # call (LAST_DIRECTOR_OP=reply) still holds the user's answer. A driver paused or killed while the retry's
        # worker ran must have the next one make that call again, not resume the job without the answer.
        for n, how in enumerate(("paused", "killed")):
            with self.subTest(how):
                if n:
                    self.doCleanups()
                    self.setUp()
                relay = self.relay_file()
                self.interrupted(OPEN_RELAY=str(relay))
                runbox.emit(self.run_dir, "RELAY", str(relay))
                self.answer("reply-file", str(self.relay_file("001-from-user.md", "Approach A\n")))
                self.behave("usage")
                self.drive()
                self.assertEqual((self.stopped(), self.st("LAST_DIRECTOR_OP")), (("stopped", "needs-user"), "reply"),
                                 self.output)
                self.answer("reply-word", "retry")
                self.behave({"do": "script", "session_id": "dir_1", "steps": [
                    {"event": {"event": "init", "conversation_id": "dir_1", "init": {}}}, {"sleep": 60}]})
                proc = self.drive_process()
                self.wait_until(lambda: "init conv=dir_1\n" in self.progress(), "the retried reply's worker")
                time.sleep(0.2)
                proc.terminate() if how == "paused" else proc.kill()
                proc.wait(timeout=20)
                self.run_to_a_relay("dir_1")
                self.assertEqual(self.made(), [("reply", "dir_1")] * 3, self.output)
                self.assertIn("Approach A", self.calls()[2]["prompt"])
                self.assertIsNone(self.st("LAST_DIRECTOR_OP"))

    def test_interrupted_design_director_is_resumed_in_its_conversation(self):
        self.set_state(STEP="1 probe")
        self.behave({"do": "script", "session_id": "dir_1", "steps": [
            {"event": {"event": "init", "conversation_id": "dir_1", "init": {}}}, {"sleep": 60}]})
        proc = self.drive_process()
        self.wait_until(lambda: self.st().get("WORKER_CONV") == "dir_1", "the Flight Director's conversation")
        proc.kill()  # during the job's start: only WORKER_CONV names the conversation
        proc.wait(timeout=10)
        self.assertEqual((self.st("DIRECTOR_PAIR"), self.st().get("DIRECTOR_CONVERSATION_ID")), (DIRECTOR, None))
        self.run_to_a_relay()
        self.assertEqual(self.made(), [("start", ""), ("resumed", "dir_1")], self.output)
        self.assertEqual((self.st("DIRECTOR_RESUMED"), self.st("DIRECTOR_CONVERSATION_ID")), ("start:none", "dir_1"))
        spec = Path(self.st("LAST_DIRECTOR_SPEC"))
        built = spec.with_name(spec.name.replace("-resumed.txt", ".txt"))
        self.assertNotEqual(built, spec)
        self.assertEqual(spec.read_text(encoding="utf-8"), "You were interrupted while working on this job. "
                         "Carry on with it.\n\n" + built.read_text(encoding="utf-8"))
        self.assertEqual(self.calls()[1]["prompt"], spec.read_text(encoding="utf-8"))
        self.assertIn("mission-control Flight Director job: start", spec.read_text(encoding="utf-8"))

    def test_what_is_resumed(self):
        worker = {"DIRECTOR_CONVERSATION_ID": None, "WORKER_CONV": "dir_7"}
        for name, state, first in (
                ("the open conversation", {"WORKER_CONV": "dir_7", "WORKER_TAG": "director-x"}, ("resumed", "dir_1")),
                ("a director worker's", {**worker, "WORKER_TAG": "director-start-1"}, ("resumed", "dir_7")),
                ("another worker's", {**worker, "WORKER_TAG": "lens-1"}, ("resume", "")),
                ("no conversation", {"DIRECTOR_CONVERSATION_ID": None}, ("resume", "")),
                ("another pair", {"DIRECTOR_PAIR": GROUND}, ("resume", "")),
                ("no pair recorded", {"DIRECTOR_PAIR": None}, ("resume", "")),
                ("tried for this job", {"DIRECTOR_RESUMED": "lens-done:/r/lens-1.md"}, ("resume", "")),
                ("tried for another job", {"DIRECTOR_RESUMED": "lens-done:/r/lens-0.md"}, ("resumed", "dir_1"))):
            with self.subTest(name):
                n = len(self.calls())
                self.interrupted(**{"WORKER_CONV": None, "WORKER_TAG": None, "DIRECTOR_RESUMED": None,
                                    "FALLBACKS": None, **state})
                answers = [self.fd("RESULT: RESUMED", "dir_2")] if first[0] == "resume" else []
                self.set_state(DELIVERED_ANSWER=len(self.outbox()), OPEN_RELAY=None)
                self.run_to_a_relay(first[1] or "dir_2", *answers)
                self.assertEqual(self.made()[n], first, self.output)

    def test_a_failed_resume_starts_the_fallback(self):
        for how in ("lost", "failed"):
            with self.subTest(how):
                n = len(self.calls())
                self.interrupted(DIRECTOR_RESUMED=None, FALLBACKS=None)
                self.set_state(DELIVERED_ANSWER=len(self.outbox()), OPEN_RELAY=None)
                if how == "lost":
                    self.expire("dir_1")
                    failure = []
                else:
                    self.expire("nothing")
                    failure = ["error"]
                self.run_to_a_relay("dir_2", *failure, self.fd("RESULT: RESUMED", "dir_2"))
                self.assertEqual(self.made()[n:], [("resumed", "dir_1"), ("resume", ""), ("lens-done", "dir_2")],
                                 self.output)

    def test_a_retry_after_a_usage_limit_repeats_the_resumed_spec(self):
        self.interrupted()
        self.behave("usage")
        self.drive()
        self.assertEqual(self.items()[-1][0], "PROMPT", self.output)
        self.answer("reply-word", "retry")
        self.run_to_a_relay()
        first, retried = self.calls()
        self.assertEqual(self.made(), [("resumed", "dir_1"), ("resumed", "dir_1")], self.output)
        self.assertEqual(retried["prompt"], first["prompt"])

    def test_a_resume_held_back_before_it_starts_is_still_to_be_tried(self):
        self.interrupted()
        runbox.beat(self.run_dir, now=time.time() - 10 ** 6)
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "unattended"), self.output)
        self.assertEqual((self.calls(), self.st().get("DIRECTOR_RESUMED")), ([], None))
        runbox.beat(self.run_dir)
        self.run_to_a_relay()
        self.assertEqual(self.made(), [("resumed", "dir_1")], self.output)

    def test_a_fallback_held_back_is_not_counted_and_leaves_no_old_conversation_to_resume(self):
        # The conversation was started on another pair: resumed later on the fallback's, it would be on the wrong one.
        self.interrupted(DIRECTOR_PAIR=GROUND, WORKER_CONV="dir_7", WORKER_TAG="director-start-1")
        runbox.beat(self.run_dir, now=time.time() - 10 ** 6)
        for _ in range(3):
            self.drive()
            self.assertEqual(self.stopped(), ("stopped", "unattended"), self.output)
        self.assertEqual((self.calls(), self.items(), self.st().get("FALLBACKS") or "0"), ([], [], "0"))
        runbox.beat(self.run_dir)
        self.run_to_a_relay("dir_2", self.fd("RESULT: RESUMED", "dir_2"))
        self.assertEqual(self.made()[0], ("resume", ""), self.output)

    def test_fallback_input_names_the_open_relay(self):
        # The user answered, and the conversation that asked could not take the answer.
        relay = self.run_dir / "relay" / "a relay with spaces-to-user.md"
        relay.write_text("Pick one.\n", encoding="utf-8")
        self.set_state(STEP="go")
        self.calling(lambda d: stations.send_job(d, "lens-done", "/r/lens-1.md"))
        self.behave(self.fd(f'RESULT: RELAY "{relay}"'))
        self.drive()
        reply = self.relay_file("001-from-user.md", "Approach A\n")
        self.answer("reply-file", str(reply))
        self.set_state(STEP="2 design")
        self.expire("dir_1")
        self.run_to_a_relay("dir_2", self.fd("RESULT: RESUMED", "dir_2"))
        self.assertEqual(self.made()[1:], [("reply", "dir_1"), ("resume", ""), ("lens-done", "dir_2")], self.output)
        self.assertIn(f"\nInput: open-relay={relay}\n", self.calls()[2]["prompt"])

    def test_fallback_input_is_none_without_an_open_relay(self):
        # A notice after the user's answer shows that the conversation took it: that relay is no longer open.
        relay = self.relay_file()
        notice = self.relay_file("notify-001.md", "Reviewing.\n")
        self.interrupted()
        self.set_state(OPEN_RELAY=str(relay), STEP="go")
        self.calling(lambda d: stations._deliver_relay(d, {}, {"args": [str(self.relay_file("001-from-user.md"))]}))
        self.behave(self.fd(f"RESULT: NOTIFY {notice}"), "error", self.fd("RESULT: RESUMED", "dir_2"),
                    self.fd(f"RESULT: RELAY {self.relay_file('002-to-user.md')}", "dir_2"))
        runbox.emit(self.run_dir, "RELAY", str(relay))
        self.set_state(DELIVERED_ANSWER=len(self.outbox()))
        self.drive()
        self.assertEqual(self.made()[2][0], "resume", self.output)
        self.assertIn("\nInput: none\n", self.calls()[2]["prompt"])

    def test_third_fallback_in_a_row_asks(self):
        for word in ("retry", "stop"):
            with self.subTest(word):
                n = len(self.calls())
                self.interrupted(DIRECTOR_CONVERSATION_ID=None, FALLBACKS=None)
                self.set_state(DELIVERED_ANSWER=len(self.outbox()), OPEN_RELAY=None)
                self.behave("error", "error")
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
                self.assertEqual([what for what, _ in self.made()[n:]], ["resume", "resume"], self.output)
                kind, args = self.items()[-1]
                self.assertEqual((kind, args[1:]), ("PROMPT", ["retry", "stop"]))
                self.assertEqual(Path(args[0]).read_text(encoding="utf-8"), self.LOST_THRICE + "\n")
                self.assertEqual(self.st("DRIVER_PROMPT"), "fallbacks")
                if word == "retry":
                    self.answer("reply-word", "retry")
                    # Another two may be lost before it asks again: the count began again.
                    self.run_to_a_relay("dir_2", "error", self.fd("RESULT: RESUMED", "dir_2"))
                    self.assertEqual([what for what, _ in self.made()[n + 2:]], ["resume", "resume", "lens-done"],
                                     self.output)
                    self.assertEqual(self.st("FALLBACKS"), "0")
                else:
                    d = self.driver()
                    driver.PROMPTS["fallbacks"](d, "stop")
                    self.assertTrue(d.stop_requested)
                    self.assertEqual(len(self.calls()), n + 2)

    def test_a_job_that_keeps_losing_the_flight_director_asks_although_every_fallback_resumes(self):
        # A fallback's RESUMED says only that it read the documents: the job it takes over has got no further.
        resumed = self.fd("RESULT: RESUMED", "dir_2")
        notice = {"do": "response", "text": f"RESULT: NOTIFY {self.relay_file('notify-001.md', 'On it.')}\n"}
        for how, loss in (("the call fails", ["error"]),
                          ("a result nothing takes", [{"do": "response", "text": "RESULT: BOGUS\n"}]),
                          ("a notice, then the call fails", [notice, "error"])):
            with self.subTest(how):
                n = len(self.calls())
                self.interrupted(STEP="go", FALLBACKS=None)
                self.set_state(DELIVERED_ANSWER=len(self.outbox()), OPEN_RELAY=None)
                self.calling(lambda d: stations.send_job(d, "lens-done", "/r/lens-1.md"))
                self.behave(*loss, resumed, *loss, resumed, *loss)
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
                self.assertEqual(self.st("DRIVER_PROMPT"), "fallbacks", self.output)
                jobs = [what for what, _ in self.made()[n:] if what in ("resume", "lens-done")]
                # A notice's acknowledgement is neither: it is left out.
                self.assertEqual(jobs, ["lens-done", "resume", "lens-done", "resume", "lens-done"], self.output)

    def test_a_result_that_takes_the_job_onward_ends_the_count(self):
        # Two fallbacks ran, the job then got somewhere, and a later loss gets a fallback again.
        concepts = self.tmp / "concepts.md"
        concepts.write_text("concepts\n", encoding="utf-8")
        with self.subTest("a result the run takes"):
            self.interrupted(STEP="go", FALLBACKS="2")
            self.calling(lambda d: stations.send_job(d, "lens-done", "/r/lens-1.md"))
            self.behave(self.fd(f"RESULT: NEED lens {concepts}"), "write-output", "error",
                        self.fd("RESULT: RESUMED", "dir_2"))
            self.run_to_a_relay("dir_2")
            self.assertEqual(self.st("DRIVER_PROMPT"), None, self.output)
            self.assertEqual([what for what, _ in self.made()].count("resume"), 1, self.output)
        with self.subTest("a relay"):
            self.interrupted(STEP="go", FALLBACKS="2")
            self.set_state(DELIVERED_ANSWER=len(self.outbox()))
            self.calling(lambda d: stations.send_job(d, "lens-done", "/r/lens-2.md"))
            self.run_to_a_relay("dir_1")
            self.assertEqual(self.st("FALLBACKS"), "0", self.output)


class ResumeJobText(unittest.TestCase):
    def test_resume_job_tells_the_director_to_read_the_relays(self):
        text = (SCRIPTS.parent / "references" / "flight-director" / "design.md").read_text(encoding="utf-8")
        section = text.split("\n## JOB: resume\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("RELAY_DIR", section)
        self.assertIn("open-relay=", section)


class SetUp(DesignBase):
    def setUp(self):
        super().setUp()
        self.task_loop = []  # STEP each time the driver reached the task loop, where the set-up ends

        def task_loop(d):
            self.task_loop.append(d.state().get("STEP"))
            raise driver.Stop("done")

        driver.STATIONS["run_task"] = task_loop  # DriverBase puts the table back

    def assert_task_loop(self, times=1):
        self.assertEqual((self.task_loop, self.stopped()), (["run_task start"] * times, ("stopped", "done")),
                         f"{self.items()}\n{self.output}")

    def approve(self, manifest, *replies):
        """The Flight Director approves the plan; replies are what the fake answers the jobs the set-up sends."""
        self.behave({"do": "response", "text": f"RESULT: PLAN_APPROVED {manifest}\n", "conv_id": "dir_1"}, *replies)
        self.calling(lambda d: stations.send_job(d, "plan-review-done", "/r/plan-review-1.md"), stop=False)
        self.drive()

    def jobs(self):
        """The jobs fresh Flight Directors were started on after the one that approved the plan."""
        found = [re.search(r'"JOB: ([a-z0-9-]+)" section', c["prompt"]) for c in self.calls()[1:]]
        return [m.group(1) for m in found if m]

    def says(self):
        return [args[0] for kind, args in self.items() if kind == "SAY"]

    def fixed(self, manifest, result, **values):
        """A Flight Director reply that rewrites the manifest with these values, then gives result."""
        keys = {k: v for k, v in (line.split("=", 1) for line in manifest.read_text(encoding="utf-8").splitlines())}
        keys.update(values)
        return {"do": "response", "text": f"RESULT: {result}\n", "edit": str(manifest),
                "edit_text": "".join(f"{k}={v}\n" for k, v in keys.items())}

    def test_plan_approved_sets_up_execution(self):
        manifest = self.commit_plan()
        self.clear_styles(GROUND)
        self.approve(manifest, "ok")  # the test launch of GROUND_CREW_PAIR, the plan's one unprobed pair
        self.assert_task_loop()
        plan = manifest.parent
        for key, value in (("FEATURE_BRANCH", "mission-feature"), ("DESIGN_FILE", str(plan / "design.md")),
                           ("DECISIONS_LOG", str(plan / "decisions.md")), ("TASKS", "01 02"),
                           ("GROUND_CREW_PAIR", GROUND), ("FLIGHT_MANIFEST", str(manifest)), ("BASELINE_SKIP", ""),
                           ("DRIFT_CHECK", "no"), ("PHASE", "execution"), ("BASELINE_OK", "yes"),
                           ("STEP3_PROBED", "yes"), ("META_FAILS", "0"), ("STEP", "run_task start"),
                           ("DIRECTOR_CONVERSATION_ID", None), ("DIRECTOR_KEEP_OPEN", None)):
            self.assertEqual(self.st(key), value, key)
        impl = Path(self.st("IMPL_WORKTREE"))
        self.assertTrue((impl / ".git").exists(), impl)
        self.assertEqual(sh("git", "-C", str(impl), "rev-parse", "HEAD"), self.base)
        self.assertEqual((self.run_dir / "queue.txt").read_text(encoding="utf-8"), "01 02\n")
        self.assertIn("OK", (self.run_dir / "validate-1.txt").read_text(encoding="utf-8"))
        self.assertEqual(len(list((self.run_dir / "gates").glob("baseline-*.log"))), 1)
        self.assertEqual(self.says(), ["Plan approved: 2 tasks. Implementation is starting.",
                                       f"Live progress: {self.run_dir}/progress.log (worker logs in "
                                       f"{self.run_dir}/logs/)."])
        self.assertEqual(self.calls()[-1]["model"], "small-high")
        self.assertEqual(self.jobs(), [])

    def test_one_task_is_said_in_the_singular(self):
        self.approve(self.commit_plan(TASKS="01"))
        self.assertEqual(self.says()[0], "Plan approved: 1 task. Implementation is starting.", self.output)
        self.assertEqual((self.run_dir / "queue.txt").read_text(encoding="utf-8"), "01\n")

    def test_failing_baseline_sends_baseline_failed_and_the_third_failure_is_an_error(self):
        manifest = self.commit_plan(VERIFY_1="false")
        self.approve(manifest, self.fixed(manifest, "FLIGHT_MANIFEST_FIXED"),
                     self.fixed(manifest, "FLIGHT_MANIFEST_FIXED"))
        self.assertEqual(self.jobs(), ["baseline-failed", "baseline-failed"], self.output)
        logs = sorted((self.run_dir / "gates").glob("baseline-*.log"))
        self.assertEqual(len(logs), 3)
        self.assertIn(f"Input: {logs[0]}", self.calls()[1]["prompt"])
        self.assertEqual(self.items()[-1], ("ERROR", [f"baseline failed three times: {logs[-1]}"]))
        self.assertEqual((self.st("BASELINE_FAILS"), self.st("BASELINE_OK")), ("3", None))
        self.assertEqual(self.stopped(), ("stopped", "error"))
        self.assertFalse(self.says())

    def test_a_fixed_baseline_skip_is_read_again(self):
        manifest = self.commit_plan(VERIFY_1="false")
        self.approve(manifest, self.fixed(manifest, "FLIGHT_MANIFEST_FIXED", BASELINE_SKIP="VERIFY_1"))
        self.assert_task_loop()
        self.assertEqual((self.st("BASELINE_SKIP"), self.st("BASELINE_OK"), self.st("BASELINE_FAILS")),
                         ("VERIFY_1", "yes", "1"))
        self.assertEqual(len(self.says()), 2)

    def test_stop_from_baseline_failed_asks_for_the_report(self):
        self.approve(self.commit_plan(VERIFY_1="false"), {"do": "response", "text": "RESULT: STOP\n"})
        self.assertTrue((self.run_dir / "reported").exists(), self.output)
        self.assertFalse(self.says())

    def test_bad_meta_sends_fix_meta_and_rereads_the_ground_crew_pair(self):
        manifest = self.commit_plan(GROUND_CREW_PAIR="antigravity:nosuch@high")
        self.approve(manifest, self.fixed(manifest, "META_FIXED", GROUND_CREW_PAIR=GROUND))
        self.assert_task_loop()
        self.assertEqual(self.jobs(), ["fix-meta"])
        fix = self.calls()[1]
        self.assertEqual(fix["model"], "big-high")  # STEP3_PROBED is not set yet: the Flight Director's own pair
        validate = self.run_dir / "validate-1.txt"
        self.assertIn(f"Input: {validate}", fix["prompt"])
        self.assertIn("PROBLEM", validate.read_text(encoding="utf-8"))
        self.assertEqual((self.st("GROUND_CREW_PAIR"), self.st("META_FAILS"), self.st("STEP3_PROBED")),
                         (GROUND, "0", "yes"))
        self.assertEqual(len(self.says()), 2)

    def test_the_third_failed_validation_is_an_error(self):
        manifest = self.commit_plan(GROUND_CREW_PAIR="antigravity:nosuch@high")
        self.approve(manifest, {"do": "response", "text": "RESULT: META_FIXED\n"},
                     {"do": "response", "text": "RESULT: META_FIXED\n"})
        self.assertEqual(self.jobs(), ["fix-meta", "fix-meta"], self.output)
        self.assertEqual(self.items()[-1],
                         ("ERROR", [f"the plan failed validation three times: {self.run_dir / 'validate-3.txt'}"]))
        self.assertEqual(self.st("META_FAILS"), "3")

    def test_a_plan_pair_that_fails_its_test_launch_goes_back_as_fix_meta(self):
        manifest = self.commit_plan()
        self.clear_styles(GROUND)
        self.approve(manifest, "fail", "fail", {"do": "response", "text": "RESULT: META_FIXED\n"}, "ok")
        self.assert_task_loop()
        self.assertEqual(self.jobs(), ["fix-meta"])
        problems = next(p for p in sorted(self.run_dir.glob("validate-*.txt"))
                        if "GROUND_CREW_PAIR failed its test launch" in p.read_text(encoding="utf-8"))
        self.assertIn(f"Input: {problems}", self.calls()[3]["prompt"])
        self.assertEqual((self.st("META_FAILS"), self.st("STEP3_PROBED")), ("0", "yes"))
        self.assertEqual(len(self.says()), 2)

    def test_restart_in_setup_skips_a_passed_baseline(self):
        manifest = self.commit_plan(VERIFY_1="false")
        self.set_state(PHASE="execution", STEP="3 setup", FLIGHT_MANIFEST=str(manifest), BASELINE_OK="yes")
        self.drive()
        self.assert_task_loop()
        self.assertEqual(list((self.run_dir / "gates").glob("baseline-*.log")), [])
        self.assertEqual((self.st("FEATURE_BRANCH"), self.st("STEP3_PROBED")), ("mission-feature", "yes"))
        self.assertTrue(Path(self.st("IMPL_WORKTREE")).is_dir())
        # A restart after the worktree was made reuses it.
        self.set_state(STEP="3 setup")
        self.drive()
        self.assert_task_loop(times=2)

    def test_what_a_killed_baseline_left_is_removed_before_it_runs_again(self):
        # Killed where it could not put the worktree back (SIGKILL, a dead machine), the baseline leaves its build
        # output; run again on the next start, it must not stop the run with TREE_DIRTY.
        manifest = self.commit_plan()
        self.set_state(PHASE="execution", STEP="3 setup", FLIGHT_MANIFEST=str(manifest), BASELINE_OK="yes")
        self.drive()  # makes the implementation worktree
        impl = Path(self.st("IMPL_WORKTREE"))
        (impl / "build-artifact.out").write_text("built\n", encoding="utf-8")
        self.set_state(STEP="3 setup", BASELINE_OK=None, GATE_RUNNING=f"{self.base} {impl}")
        self.drive()
        self.assert_task_loop(times=2)
        self.assertEqual(self.st("BASELINE_OK"), "yes", self.output)
        self.assertFalse((impl / "build-artifact.out").exists())
        self.assertIsNone(self.st("GATE_RUNNING"))

    def test_a_failed_init_impl_is_an_error(self):
        sh("git", "-C", str(self.main), "branch", "mission-feature", self.base)  # a branch the user already has
        self.approve(self.commit_plan())
        (kind, (what,)) = self.items()[-1]
        self.assertEqual(kind, "ERROR", self.output)
        self.assertTrue(what.startswith("init-impl: ERROR feature branch mission-feature already exists"), what)
        self.assertEqual(self.stopped(), ("stopped", "error"))



class SwitchAndAttach(DesignBase):
    SWITCH_TEXT = ('The test launch of antigravity:small@medium failed. Say "capcom: switch" to pick again, or '
                   '"capcom: stop" to end the run.')

    def setUp(self):
        super().setUp()
        self.set_state(PHASE="execution", STEP="t")

    def launches(self):
        """(model, effort) of each test launch, in order."""
        return [c["model"] for c in self.calls() if c["prompt"].startswith("This is a launch test.")]

    def work(self):
        return [c["prompt"] for c in self.calls() if c["prompt"].startswith("Test work:")]

    def test_switch_probe_runs_before_anything_else(self):
        # switch.py apply changed the Crew pick and set SWITCH_PROBE: the new pair and its top have no launch style.
        self.set_state(SWITCH_PROBE="yes", ROLE_CREW="antigravity:small@medium", CREW_TOP="max")
        self.behave("ok", "ok")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "done"), self.output)
        self.assertEqual(self.launches(), ["small-medium", "small-max"])
        self.assertEqual([c["prompt"].startswith("This is a launch test.") for c in self.calls()],
                         [True, True, False, False])
        self.assertEqual(self.trace(), ["t", "t2"])
        self.assertIsNone(self.st("SWITCH_PROBE"))
        self.assertEqual(self.st("LAUNCH_STYLE_antigravity_small_medium"), "slug")

    def test_a_failed_launch_after_a_switch_is_fatal_and_keeps_the_key(self):
        self.set_state(SWITCH_PROBE="yes", ROLE_CREW="antigravity:small@medium", CREW_TOP="max")
        self.behave("fail", "fail")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "fatal"), self.output)
        (kind, (path,)), = self.items()
        self.assertEqual(kind, "FATAL")
        self.assertTrue(Path(path).read_text(encoding="utf-8").rstrip().endswith(self.SWITCH_TEXT))
        self.assertEqual(self.st("SWITCH_PROBE"), "yes")
        self.assertEqual(self.trace(), [])

    def test_attach_at_start_probes_the_resume_set_if_changed(self):
        # The resume set: the three picks' pairs and the Crew's top, and the reviewers of the queued task and
        # GROUND_CREW_PAIR (one pair here).
        resume = ["big-high", "g-high", "g-xhigh", "small-high"]
        now = "antigravity:1.5.9"  # the fixture catalog's harness versions
        for how, versions, launched in (("attach", "antigravity:0.1", resume), ("attach", now, []),
                                        ("adopted", "antigravity:0.1", resume), ("neither", "antigravity:0.1", [])):
            with self.subTest(how=how, versions=versions):
                world = json.loads(self.world.read_text())
                self.world.write_text(json.dumps({**world, "calls": []}))
                self.set_state(STEP="t", STATE_VERSION=None if how == "adopted" else "2",
                               PROBE_HARNESS_VERSIONS=versions)
                if how == "attach":
                    runbox.request(self.run_dir, "attach", session=f"other-{versions}")
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "done"), self.output)
                self.assertEqual(self.launches(), launched)
                self.assertEqual(len(self.work()), 2)
                self.assertEqual(self.st("PROBE_HARNESS_VERSIONS"), now if how != "neither" else versions)
                self.assertEqual(self.st("STATE_VERSION"), "2")

    def test_the_test_launch_at_a_start_does_not_settle_a_step(self):
        # A driver killed soon after every start must still be caught by its second crash.
        self.set_state(STEP="done", DRIVER_CRASHES=1)
        runbox.request(self.run_dir, "attach", session="other")
        self.drive()
        self.assertEqual(self.trace(), ["done"], self.output)
        self.assertEqual(self.st("DRIVER_CRASHES"), "1")

    def test_a_failed_launch_at_an_attach_is_fatal_with_the_intake_text(self):
        self.set_state(PROBE_HARNESS_VERSIONS="antigravity:0.1")
        runbox.request(self.run_dir, "attach", session="other")
        self.behave("fail", "fail")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "fatal"), self.output)
        path = self.items()[-1][1][0]
        self.assertTrue(Path(path).read_text(encoding="utf-8").rstrip().endswith(
            f"The test launch of {DIRECTOR} failed, so the run stops here."))
        self.assertEqual(self.work(), [])

    def test_an_attach_read_while_running_does_not_test_launch(self):
        # Its pairs already launch under the harness versions it started with; the next start checks them.
        self.set_state(STEP="attach-now", PROBE_HARNESS_VERSIONS="antigravity:0.1")
        seen = {}

        def attach_now(d):
            runbox.request(d.run_dir, "attach", session="other")
            d.read_inbox()
            seen["read"] = d.state().get("LISTENER_LABEL")
            d.state().set(STEP="t")

        driver.STATIONS["attach-now"] = attach_now
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "done"), self.output)
        self.assertEqual((seen, self.launches(), len(self.work())), ({"read": "other"}, [], 2))
        self.assertIsNone(self.st("RESUME_PROBE_OWED"))

    def test_fallback_item_starts_a_fallback_in_the_design_phase(self):
        self.set_state(PHASE="design", STEP="run_design job", LAST_JOB="lens-done", LAST_JOB_INPUT="/r/lens-1.md")
        runbox.request(self.run_dir, "fallback", session="test")
        self.behave({"do": "response", "text": "RESULT: RESUMED\n", "conv_id": "dir_2"},
                    {"do": "response", "text": f"RESULT: RELAY {self.relay_file()}\n", "conv_id": "dir_2"})
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        resume, again = self.calls()
        self.assertIn("JOB: resume", resume["prompt"])
        self.assertIn("mission-control Flight Director job: lens-done", again["prompt"])
        self.assertIsNone(self.st("FALLBACK_REQUESTED"))

    def stopped_at_a_relay(self):
        """A design-phase run stopped for the answer to a relay its Flight Director (dir_1) asked: the relay's path."""
        relay = self.relay_file()
        self.set_state(PHASE="design", STEP="go")
        self.calling(lambda d: stations.send_job(d, "lens-done", "/r/lens-1.md"))
        self.behave({"do": "response", "text": f"RESULT: RELAY {relay}\n", "conv_id": "dir_1"})
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.set_state(STEP="2 design")
        return relay

    def fallback_that_asks_again(self):
        """Script a fallback (dir_2) that settles RESUMED, and the job sent again asking a new relay: its path."""
        again = self.relay_file("002-to-user.md", "Pick again.\n")
        self.behave({"do": "response", "text": "RESULT: RESUMED\n", "conv_id": "dir_2"},
                    {"do": "response", "text": f"RESULT: RELAY {again}\n", "conv_id": "dir_2"})
        return again

    def assert_the_fallback_took_over(self, relay, again, asked):
        """Since the relay: the fallback, told that it is open, then the job sent again to it, whose new relay the
        driver waits on; no call went to dir_1. The relay taken over (outbox item asked) counts as answered."""
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        since = self.calls()[1:]
        self.assertEqual([(c["conversation"], "JOB: resume" in c["prompt"]) for c in since],
                         [("", True), ("dir_2", False)], self.output)
        self.assertIn(f"\nInput: open-relay={relay}\n", since[0]["prompt"])
        self.assertEqual(self.items(), [("RELAY", [str(relay)]), ("RELAY", [str(again)])])
        self.assertEqual((self.st("FALLBACK_REQUESTED"), self.st("DELIVERED_ANSWER")), (None, str(asked)))

    def jobs_sent_to(self, conversation):
        """(job, input) of each Flight Director job sent to this conversation, in order."""
        jobs = []
        for call in self.calls():
            if call["conversation"] == conversation:
                job = re.match(r"mission-control Flight Director job: (\S+)", call["prompt"])
                text = re.search(r"^Input: (.*)$", call["prompt"], re.MULTILINE)
                jobs.append((job.group(1), text.group(1)) if job and text else call["prompt"][:60])
        return jobs

    def test_a_fallback_asked_for_while_a_relay_waits_starts_at_once(self):
        relay = self.stopped_at_a_relay()
        asked = self.outbox()[-1]["n"]
        runbox.request(self.run_dir, "fallback", session="test")
        again = self.fallback_that_asks_again()
        self.drive()
        self.assert_the_fallback_took_over(relay, again, asked)
        # The take-over is recorded in the inbox, where the session looks: the relay is closed to it, and the one the
        # resent job asked is the open one.
        taken = [(item["answers"], item["session"]) for item in self.inbox() if item["kind"] == "taken-over"]
        self.assertEqual(taken, [(asked, "driver")])
        self.assertEqual(driver.open_question(self.run_dir)["args"], [str(again)])

    def test_a_fallback_asked_for_after_the_relay_was_answered_takes_the_answer_with_it(self):
        relay = self.stopped_at_a_relay()
        asked = self.outbox()[-1]["n"]
        self.answer("reply-file", str(self.relay_file("001-from-user.md", "Approach A\n")))
        runbox.request(self.run_dir, "fallback", session="test")
        again = self.fallback_that_asks_again()
        self.drive()
        self.assert_the_fallback_took_over(relay, again, asked)
        # An answer is in the inbox already, so there is nothing to take over: no item says so.
        self.assertNotIn("taken-over", [item["kind"] for item in self.inbox()])

    def test_a_reply_after_the_fallback_took_the_relay_over_reaches_it_as_a_message(self):
        # The fallback reads RELAY_DIR before any answer is there and settles RESUMED, and the resent job goes on
        # without asking again. The user's answer to the relay they were shown comes in as the design loop's worker
        # settles, so the driver finds it when the loop returns.
        self.stopped_at_a_relay()
        runbox.request(self.run_dir, "fallback", session="test")
        concepts = self.tmp / "concepts.md"
        concepts.write_text("concepts\n", encoding="utf-8")
        late = self.relay_file("001-from-user.md", "Approach A\n")
        another = self.relay_file("002-to-user.md", "Which file first?\n")
        self.behave({"do": "response", "text": "RESULT: RESUMED\n", "conv_id": "dir_2"},
                    {"do": "response", "text": f"RESULT: NEED lens {concepts}\n", "conv_id": "dir_2"}, "write-output",
                    {"do": "response", "text": "RESULT: NOTED\n", "conv_id": "dir_2"},
                    {"do": "response", "text": f"RESULT: RELAY {another}\n", "conv_id": "dir_2"})
        printed, real = [], common.WorkerRunner.run

        def run(runner, spec, *args, **kwargs):
            result = real(runner, spec, *args, **kwargs)
            if Path(str(spec)).name.startswith("lens-"):  # the design loop's worker, not a Flight Director's spec
                answer = argparse.Namespace(file=str(late), word=None, landed=None)
                printed.extend(autopilot.cmd_reply(self.state, answer))
            return result

        with unittest.mock.patch.object(common.WorkerRunner, "run", run), \
                unittest.mock.patch.object(autopilot, "start", return_value="RUNNING 1"):  # the driver runs already
            self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual(printed, ["RUNNING 1"])  # not REJECTED
        self.assertEqual([item["kind"] for item in self.inbox()], ["fallback", "taken-over", "message"])
        message = self.inbox()[-1]
        self.assertEqual((message["args"], message["answers"]), ([str(late.resolve())], None))
        # After the fallback's own call: the job it sent again, the user's answer as a message, then the loop's job.
        sent = self.jobs_sent_to("dir_2")
        self.assertEqual(sent, [("lens-done", "/r/lens-1.md"), ("user-message", str(late.resolve())),
                                ("lens-done", str(self.run_dir / "lens-1.md"))], self.output)
        self.assertEqual(driver.pending_messages(self.st()), [])
        self.assertEqual([c["prompt"] for c in self.calls() if c["prompt"].startswith("User reply")], [])
        self.assertEqual(self.items()[-1], ("RELAY", [str(another)]))

    def test_the_take_over_waits_for_a_reply_that_holds_the_session_lock(self):
        # reply checks that no inbox item answers the relay, and writes its answer, under the session lock. The
        # take-over takes that lock too, so a reply that is under way comes first: its answer is in the inbox when the
        # driver looks, and the driver writes no item that would turn it into a message.
        relay = self.stopped_at_a_relay()
        asked = self.outbox()[-1]["n"]
        answer = self.relay_file("001-from-user.md", "Approach A\n")
        runbox.request(self.run_dir, "fallback", session="test")
        again = self.fallback_that_asks_again()
        reply_under_way = self.hold_lock(name=".session.lock")
        proc = self.drive_process()
        self.wait_until(lambda: self.st("FALLBACK_REQUESTED") == "yes", "the driver to read the request")
        time.sleep(1)  # long enough for it to come to the take-over, where it waits for the lock
        self.assertEqual(([item["kind"] for item in self.inbox()], len(self.calls())), (["fallback"], 1))
        runbox.request(self.run_dir, "reply-file", [str(answer)], session="test", answers=asked)
        self._end(reply_under_way)
        self.wait_until(lambda: proc.poll() is not None, "the driver to end")
        self.output = proc.output.read_text(encoding="utf-8")
        self.assert_the_fallback_took_over(relay, again, asked)
        self.assertEqual([item["kind"] for item in self.inbox()], ["fallback", "reply-file"])

    def test_a_fallback_killed_after_taking_the_relay_over_does_not_take_it_over_twice(self):
        # A driver killed after it wrote the taken-over item and before it set DELIVERED_ANSWER: the next one meets the
        # same rule, finds the item and writes no second.
        relay = self.stopped_at_a_relay()
        asked = self.outbox()[-1]["n"]
        runbox.request(self.run_dir, "taken-over", session="driver", answers=asked)
        runbox.request(self.run_dir, "fallback", session="test")
        again = self.fallback_that_asks_again()
        self.drive()
        self.assert_the_fallback_took_over(relay, again, asked)
        self.assertEqual([item["kind"] for item in self.inbox()], ["taken-over", "fallback"])

    def test_the_item_is_written_before_the_relay_counts_as_answered(self):
        # A driver stopped between the two writes (here by a signal, as it records the relay as answered) leaves the
        # request, the relay and its item. The next one finds the item, writes no second, and starts the same fallback.
        relay = self.stopped_at_a_relay()
        asked = self.outbox()[-1]["n"]
        runbox.request(self.run_dir, "fallback", session="test")
        real = common.Run.set

        def stopped_by_a_signal(run, **values):
            if "DELIVERED_ANSWER" in values:
                raise common.Interrupted("SIGTERM")
            return real(run, **values)

        with unittest.mock.patch.object(common.Run, "set", stopped_by_a_signal):
            self.drive()
        self.assertEqual(self.stopped(), ("stopped", "paused"), self.output)
        self.assertEqual([item["kind"] for item in self.inbox()], ["fallback", "taken-over"])
        self.assertEqual((self.st("FALLBACK_REQUESTED"), self.st("DELIVERED_ANSWER")), ("yes", None))
        again = self.fallback_that_asks_again()
        self.drive()
        self.assert_the_fallback_took_over(relay, again, asked)
        self.assertEqual([item["kind"] for item in self.inbox()], ["fallback", "taken-over"])

    def test_a_relay_taken_over_and_reached_again_hands_nothing_on(self):
        # The same kill, and the next driver no longer meets the rule that takes a relay over (no fallback is asked
        # for any more, say a stop was read): the item is the answer the question rule finds, and nothing is handed on.
        relay = self.stopped_at_a_relay()
        asked = self.outbox()[-1]["n"]
        runbox.request(self.run_dir, "taken-over", session="driver", answers=asked)
        reached = []
        self.calling(lambda d: reached.append(d.state().get("DELIVERED_ANSWER")))
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "done"), self.output)  # not an error: UNROUTED answer RELAY
        self.assertEqual(reached, [str(asked)])
        self.assertEqual(self.items(), [("RELAY", [str(relay)])])
        self.assertEqual(len(self.calls()), 1)  # the one that asked the relay: no reply went to its conversation
        self.assertIn("a relay a fallback took over needs no answer", self.mission_log())

    def test_a_fallback_waits_for_an_open_prompt(self):
        # The third fallback in a row asks the user first. Were that prompt passed over, every start would ask it again
        # and the user's "retry" would never be read.
        self.set_state(PHASE="design", STEP="run_design job", LAST_JOB="lens-done", LAST_JOB_INPUT="/r/lens-1.md",
                       FALLBACKS=2)
        runbox.request(self.run_dir, "fallback", session="test")
        for start in ("first", "unanswered"):
            with self.subTest(start):
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
                self.assertEqual([(kind, args[1:]) for kind, args in self.items()], [("PROMPT", ["retry", "stop"])])
        self.assertEqual(self.calls(), [])
        self.assertEqual([item["kind"] for item in self.inbox()], ["fallback"])  # only a relay is taken over
        self.answer("reply-word", "retry")
        self.behave({"do": "response", "text": "RESULT: RESUMED\n", "conv_id": "dir_2"},
                    {"do": "response", "text": f"RESULT: RELAY {self.relay_file()}\n", "conv_id": "dir_2"})
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertIn("JOB: resume", self.calls()[0]["prompt"])
        self.assertIsNone(self.st("FALLBACK_REQUESTED"))

    def test_a_fallback_waits_out_a_usage_wait(self):
        # The fallback would run on the same sign-in as the limited call and meet the same limit: the retry comes first.
        message = self.relay_file("001-from-user.md", "Also cover the empty case.\n")
        spec = self.tmp / "limited-job.txt"
        spec.write_text("The limited job.\n", encoding="utf-8")
        # A wait whose deadline has passed. The switch is on, so the fallback may follow the retry in this drive.
        self.set_state(PHASE="design", STEP="2 design", LAST_JOB="user-message", LAST_JOB_INPUT=str(message),
                       PENDING_MESSAGES=driver.join_messages([message]), DIRECTOR_CONVERSATION_ID="dir_1",
                       DIRECTOR_KEEP_OPEN="yes", USAGE_WAIT_UNTIL=int(time.time()) - 1, USAGE_RETRY_CALL="director",
                       LAST_DIRECTOR_OP="send", LAST_DIRECTOR_ARG=str(spec), AFTER_LIMIT="continue")
        runbox.request(self.run_dir, "fallback", session="test")
        self.behave({"do": "response", "text": "RESULT: NOTED\n", "conv_id": "dir_1"},
                    {"do": "response", "text": "RESULT: RESUMED\n", "conv_id": "dir_2"},
                    {"do": "response", "text": f"RESULT: RELAY {self.relay_file()}\n", "conv_id": "dir_2"})
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        retried, fallback = self.calls()[:2]
        self.assertEqual((retried["conversation"], retried["prompt"]), ("dir_1", "The limited job.\n"), self.output)
        self.assertIn("JOB: resume", fallback["prompt"])

    def test_a_fallback_waits_for_a_usage_prompt_left_to_ask_again(self):
        # "pause" or "switch" at the Flight Director's usage-limit prompt leaves it to be asked again.
        self.set_state(PHASE="design", STEP="2 design", LAST_JOB="lens-done", LAST_JOB_INPUT="/r/lens-1.md",
                       OPEN_USAGE_PROMPT="yes", LAST_DIRECTOR_OP="notify-ack")
        runbox.request(self.run_dir, "fallback", session="test")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual([(kind, args[1:]) for kind, args in self.items()],
                         [("PROMPT", ["retry", "switch", "pause", "stop"])])
        self.assertEqual((self.calls(), self.st("FALLBACK_REQUESTED")), ([], "yes"))

    def test_a_fallback_that_started_is_not_started_again_by_the_next_driver(self):
        # The fallback answers RESUMED and the resent job asks for a lens pass; nobody has listened by the time its
        # worker is due, so the driver stops as unattended. The fallback the request asked for has already run.
        concepts = self.tmp / "concepts.md"
        concepts.write_text("concepts\n", encoding="utf-8")
        self.set_state(PHASE="design", STEP="run_design job", LAST_JOB="lens-done", LAST_JOB_INPUT="/r/lens-1.md")
        runbox.request(self.run_dir, "fallback", session="test")
        self.behave({"do": "response", "text": "RESULT: RESUMED\n", "conv_id": "dir_2"},
                    {"do": "response", "text": f"RESULT: NEED lens {concepts}\n", "conv_id": "dir_2"})
        launches = []

        def clock():
            launches.append(1)  # the driver reads its clock once per worker it is about to start
            return time.time() + (0 if len(launches) <= 2 else 10 ** 6)

        self.drive(clock=clock)
        self.assertEqual(self.stopped(), ("stopped", "unattended"), self.output)
        self.assertEqual(len(self.calls()), 2)
        self.assertIsNone(self.st("FALLBACK_REQUESTED"))
        self.behave("write-output", {"do": "response", "text": f"RESULT: RELAY {self.relay_file()}\n",
                                     "conv_id": "dir_2"})
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
        self.assertEqual([c for c in self.calls() if "JOB: resume" in c["prompt"]], [self.calls()[0]])

    def test_a_fallback_that_ends_in_an_error_is_left_to_the_next_driver(self):
        self.set_state(PHASE="design", STEP="run_design job", TOPIC=None)  # the fallback's spec cannot be filled
        runbox.request(self.run_dir, "fallback", session="test")
        self.drive()
        self.assertEqual(self.items(), [("ERROR", ["MISSING_STATE TOPIC"])], self.output)
        self.assertEqual(self.st("FALLBACK_REQUESTED"), "yes")

    def test_a_fallback_item_after_plan_approval_is_skipped(self):
        runbox.request(self.run_dir, "fallback", session="test")
        self.drive()
        self.assertEqual(self.stopped(), ("stopped", "done"), self.output)
        self.assertEqual(self.trace(), ["t", "t2"])
        self.assertIsNone(self.st("FALLBACK_REQUESTED"))
        self.assertIn("fallback", self.progress())


class PausedWork(DesignBase):
    """Work a pause stopped, when the next driver starts another worker before it goes on: a test launch after a switch
    of picks or a harness update, or a waiting message's job. A new worker's start drops WORKER_CONV, and the paused
    work must still be resumed in its conversation."""

    NEW_SAFETY = "antigravity:small@medium"  # no launch style is recorded for it, so a switch to it is test-launched

    def paused(self, conv):
        """A driver in a process of its own, paused while its worker, in conversation conv, is at work."""
        self.behave({"do": "script", "session_id": conv,
                     "steps": [{"event": {"event": "init", "conversation_id": conv, "init": {}}}, {"sleep": 60}]})
        proc = self.drive_process()
        # The runner logs this line after it has recorded WORKER_CONV, and then waits for more output. The signal must
        # find it waiting: one that lands as the wait begins can leave Python's queue.get as a RuntimeError, which
        # would end the driver as error instead of paused.
        self.wait_until(lambda: f"init conv={conv}\n" in self.progress(), "the worker's first line")
        time.sleep(0.2)
        proc.terminate()  # the signal "capcom: pause" and "capcom: switch" send
        self.assertEqual(proc.wait(timeout=20), 0, proc.output.read_text())
        self.assertEqual(self.stopped(), ("stopped", "paused"), f"{self.items()}\n{proc.output.read_text()}")

    def switch_safety(self):
        """switch.py apply, as "capcom: switch" runs it once the run is paused, here with a new Safety pick only. Like
        the two below, it returns the fake's script for the workers the next driver starts before the paused work."""
        s = self.st()
        done = subprocess.run([sys.executable, "-I", str(SCRIPTS / "switch.py"), "--state", str(self.state), "apply",
                               "--director", s["ROLE_DIRECTOR"], "--safety", self.NEW_SAFETY, "--crew", s["ROLE_CREW"],
                               "--session-harness", "antigravity"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return ["ok"]  # the test launch of the new pick

    def update_the_harness(self):
        """A harness updated itself during the pause, and a session attaches: the resume set is test-launched."""
        self.set_state(PROBE_HARNESS_VERSIONS="antigravity:0.1")
        runbox.request(self.run_dir, "attach", session="other")
        return ["ok"] * 4  # the resume set's pairs

    def send_a_message(self):
        """A message sent during the pause: after plan approval its job comes before the task loop."""
        message = self.relay_file("001-from-user.md", "Also cover the empty case.\n")
        runbox.request(self.run_dir, "message", [str(message)], session="test")
        return [{"do": "response", "text": "RESULT: NOTED\n"}]

    def test_a_paused_first_round_is_resumed_after_the_workers_that_start_first(self):
        causes = (("a switch's test launch", self.switch_safety),
                  ("a harness update's test launch", self.update_the_harness),
                  ("a waiting message's job", self.send_a_message))
        for n, (name, cause) in enumerate(causes):
            with self.subTest(name):
                if n:
                    self.doCleanups()
                    self.setUp()
                self.set_state(PHASE="execution", STEP="run_task start", STEP3_PROBED="yes")
                self.paused("conv_first")
                first = cause()
                self.behave(*first, "usage")  # the next Crew worker meets a limit, so the driver stops to ask
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
                self.assertEqual(len(self.calls()), len(first) + 2, self.output)  # they did start before it
                crew = self.calls()[-1]
                self.assertEqual(crew["conversation"], "conv_first", self.output)
                self.assertIn("You were interrupted (the run was paused).", crew["prompt"])
                self.assertEqual(list((self.run_dir / "specs").glob("01-handoff-*")), [])

    def test_a_paused_design_flight_director_is_resumed_after_a_test_launch(self):
        causes = (("a switch's test launch", self.switch_safety),
                  ("a harness update's test launch", self.update_the_harness))
        for n, (name, cause) in enumerate(causes):
            with self.subTest(name):
                if n:
                    self.doCleanups()
                    self.setUp()
                self.set_state(STEP="1 probe")  # intake, which starts the Flight Director
                self.paused("dir_1")
                first = cause()
                self.behave(*first, {"do": "response", "text": f"RESULT: RELAY {self.relay_file()}\n",
                                     "conv_id": "dir_1"})
                self.drive()
                self.assertEqual(self.stopped(), ("stopped", "needs-user"), self.output)
                self.assertEqual(len(self.calls()), len(first) + 2, self.output)
                director = self.calls()[-1]
                self.assertEqual((director["conversation"], director["prompt"].splitlines()[0]),
                                 ("dir_1", "You were interrupted while working on this job. Carry on with it."),
                                 self.output)

    def test_a_starting_driver_records_a_kept_conversation_only_where_it_is_resumed_from(self):
        specs = self.run_dir / "specs"
        first_round = {"PHASE": "execution", "STEP": "run_task 01 impl", "CURRENT_TASK": "01", "LOOP_01": "impl",
                       "LAST_IMPL_SPEC_01": str(specs / "01-implement.txt"), "WORKER_TAG": "01-implement"}
        design = {"PHASE": "design", "STEP": "2 design", "WORKER_TAG": "director-start-1", "DIRECTOR_PAIR": DIRECTOR}
        unset = dict.fromkeys([*first_round, *design, "IMPL_CONVERSATION_ID_01", "DIRECTOR_CONVERSATION_ID"])
        # (the case, the state beside WORKER_CONV, (IMPL_CONVERSATION_ID_01, DIRECTOR_CONVERSATION_ID) after it)
        for name, state, want in (
                ("a first round", first_round, ("kept", None)),
                ("a resumed fix round", {**first_round, "LOOP_01": "fixing", "WORKER_TAG": "01-fix-1-resume",
                                         "LAST_IMPL_SPEC_01": str(specs / "01-fix-1.txt")}, ("kept", None)),
                ("a round with a recorded conversation", {**first_round, "IMPL_CONVERSATION_ID_01": "recorded"},
                 ("recorded", None)),
                ("another worker's conversation during a round",
                 {**first_round, "WORKER_TAG": "director-user-message-1", "DIRECTOR_PAIR": DIRECTOR}, (None, None)),
                ("a commit round, which is not resumed so",
                 {**first_round, "LOOP_01": "committing", "WORKER_TAG": "01-commit-1",
                  "LAST_IMPL_SPEC_01": str(specs / "01-commit-1.txt")}, (None, None)),
                ("the design Flight Director", design, (None, "kept")),
                ("an open design conversation", {**design, "DIRECTOR_CONVERSATION_ID": "open"}, (None, "open")),
                ("a Flight Director pick switched since", {**design, "DIRECTOR_PAIR": GROUND}, (None, None)),
                ("a job of the design loop", {**design, "STEP": "run_design job"}, (None, None))):
            with self.subTest(name):
                self.set_state(**{**unset, **state, "WORKER_CONV": "kept"})
                # The driver starts up, and stops before it does anything else.
                with unittest.mock.patch.object(driver.Driver, "where", side_effect=driver.Stop("done")):
                    self.drive()
                self.assertEqual((self.st("IMPL_CONVERSATION_ID_01"), self.st("DIRECTOR_CONVERSATION_ID")), want,
                                 self.output)


class UsageLimits(DesignBase):
    REPLIES = ["retry", "switch", "pause", "stop"]

    def setUp(self):
        super().setUp()
        self.catch_results()
        (self.docs_wt / "design.md").write_text("design\n", encoding="utf-8")
        sh("git", "-C", str(self.docs_wt), "add", "design.md")
        sh("git", "-C", str(self.docs_wt), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "design")

    def limited(self, call):
        """call(driver) hits a usage limit: the call the fake got, and the prompt's first line."""
        n = len(self.calls())
        self.behave("usage")
        with self.assertRaises(driver.Stop) as stop:
            call(self.driver())
        self.assertEqual(stop.exception.reason, "needs-user")
        kind, (path, *words) = self.items()[-1]
        self.assertEqual((kind, words, self.st("DRIVER_PROMPT")), ("PROMPT", self.REPLIES, "usage"))
        made, = self.calls()[n:]
        return made, Path(path).read_text(encoding="utf-8").splitlines()[0]

    def retried(self, *behaviors):
        """repeat_call with the recorded USAGE_RETRY_CALL: the calls the fake got."""
        n = len(self.calls())
        self.behave(*behaviors)
        try:
            stations.repeat_call(self.driver(), self.st("USAGE_RETRY_CALL"))
        except driver.Stop as stop:
            self.assertEqual(stop.reason, "done", self.items()[-1])  # a Flight Director result reached its route
        return self.calls()[n:]

    def test_every_usage_limit_asks_and_its_retry_makes_the_same_call(self):
        reply = self.relay_file("001-from-user.md", "Approach A\n")
        need = self.result_file("RESULT: NEED preflight-check design.md antigravity:small@medium")
        result = {"do": "response", "text": "RESULT: COMMITTED\n", "conv_id": "dir_1"}
        conversation = {"DIRECTOR_CONVERSATION_ID": "dir_1", "DIRECTOR_KEEP_OPEN": "yes"}
        fd = "The Flight Director"
        rows = (  # name, state, call, retry string, who, what the retry is answered with, state after the retry
            ("director start", {"DIRECTOR_CONVERSATION_ID": None}, lambda d: stations.send_job(d, "start", "none"),
             "director", fd, [result], {"DIRECTOR_KEEP_OPEN": "yes", "DIRECTOR_CONVERSATION_ID": "dir_1"}),
            ("director send", conversation, lambda d: stations.send_job(d, "lens-done", "/r/lens-1.md"),
             "director", fd, [result], {"LAST_JOB": "lens-done"}),
            ("director reply", conversation, lambda d: stations.director(d, "reply", file=str(reply)),
             "director", fd, [result], {}),
            ("director notify-ack", conversation, lambda d: stations.director(d, "notify-ack"),
             "director", fd, [result], {}),
            ("probe step1", {"LAUNCH_STYLE_antigravity_big_high": None}, lambda d: stations.probe(d, "step1"),
             "probe step1", f"The test launch of {DIRECTOR}", ["ok"], {"LAUNCH_STYLE_antigravity_big_high": "slug"}),
            ("probe step3", {"LAUNCH_STYLE_antigravity_small_high": None}, lambda d: stations.probe(d, "step3"),
             "probe step3", f"The test launch of {GROUND}", ["ok"], {"LAUNCH_STYLE_antigravity_small_high": "slug"}),
            ("probe pair", {}, lambda d: stations.probe(d, "pair", "antigravity:small@max"),
             "probe pair antigravity:small@max", "The test launch of antigravity:small@max", ["ok"],
             {"LAUNCH_STYLE_antigravity_small_max": "slug", "PROBE_PAIR": "antigravity:small@max"}),
            ("design", conversation, lambda d: stations.design_advance(d, result_path=need),
             "design", "The test launch of antigravity:small@medium", ["ok", "write-output", result],
             {"LAUNCH_STYLE_antigravity_small_medium": "slug", "LAST_JOB": "preflight-check-done"}),
        )
        for name, before, call, retry, who, answers, after in rows:
            with self.subTest(name):
                self.set_state(**before)
                made, first = self.limited(call)
                self.assertEqual(self.st("USAGE_RETRY_CALL"), retry)
                head = f"{who} hit its model's usage limit: "
                self.assertTrue(first.startswith(head), first)
                detail = first[len(head):]
                self.assertIn("5-hour limit", detail)
                self.assertFalse(detail.startswith("antigravity:"), detail)  # the pair is not part of the detail
                again = self.retried(*answers)
                self.assertTrue(again, "nothing was called again")
                self.assertEqual({k: again[0][k] for k in ("prompt", "model", "conversation", "cwd")},
                                 {k: made[k] for k in ("prompt", "model", "conversation", "cwd")})
                for key, value in after.items():
                    self.assertEqual(self.st(key), value, key)

    def test_the_flight_director_call_a_retry_repeats_is_recorded(self):
        reply = self.relay_file("001-from-user.md", "Approach A\n")
        self.set_state(DIRECTOR_CONVERSATION_ID="dir_1", DIRECTOR_KEEP_OPEN="yes")
        for call, op, arg in ((lambda d: stations.send_job(d, "lens-done", "x"), "send", None),
                              (lambda d: stations.director(d, "reply", file=str(reply)), "reply", str(reply)),
                              (lambda d: stations.director(d, "notify-ack"), "notify-ack", "")):
            with self.subTest(op):
                self.limited(call)
                self.assertEqual(self.st("LAST_DIRECTOR_OP"), op)
                self.assertEqual(self.st("LAST_DIRECTOR_ARG"), self.st("LAST_DIRECTOR_SPEC") if arg is None else arg)

    def test_a_retried_test_launch_after_a_switch_keeps_the_switch_text(self):
        self.set_state(SWITCH_PROBE="yes")
        self.clear_styles(DIRECTOR)
        self.behave("fail", "fail")
        with self.assertRaises(driver.Stop) as stop:
            stations.repeat_call(self.driver(), "probe step1")
        self.assertEqual(stop.exception.reason, "fatal")
        text = Path(self.items()[-1][1][0]).read_text(encoding="utf-8")
        self.assertTrue(text.rstrip().endswith(
            f'The test launch of {DIRECTOR} failed. Say "capcom: switch" to pick again, or "capcom: stop" to end '
            'the run.'), text)

    def test_a_retry_of_an_unknown_call_is_unrouted(self):
        for retry, state, emitted in (("director", {"LAST_DIRECTOR_OP": "bogus"}, "UNROUTED retry director bogus"),
                                      ("nothing here", {}, "UNROUTED retry nothing here")):
            with self.subTest(retry):
                self.set_state(**state)
                with self.assertRaises(driver.Stop) as stop:
                    stations.repeat_call(self.driver(), retry)
                self.assertEqual((stop.exception.reason, self.items()[-1]), ("error", ("ERROR", [emitted])))


class RouteCompleteness(unittest.TestCase):
    # The word after the exit code on a status line of a script's docstring. It leaves out "Exit 64  bad usage",
    # which route handles before the table.
    STATUS = re.compile(r"^\s*Exit\s+\d+\s+([A-Z][A-Z_]+)\b", re.MULTILINE)

    def test_every_design_phase_status_has_a_route(self):
        import probe
        import run_design
        import run_director

        for source, module in (("director", run_director), ("design", run_design), ("probe", probe)):
            words = self.STATUS.findall(module.__doc__)
            with self.subTest(source=source):
                self.assertTrue(words, "no status lines found in the docstring")
                self.assertEqual([w for w in words if (source, w) not in stations.ROUTES], [])


if __name__ == "__main__":
    unittest.main()
