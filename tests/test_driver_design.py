"""Tests for scripts/stations.py: the driver's routes for the Flight Director, the test launches, the design phase and
the set-up of execution. Each drives a run in this process (DriverBase.drive) against the fake CLI, or calls a route
directly. Run: bash tests/run_all.sh"""
import json
import shutil
import sys
import unittest
import unittest.mock
from pathlib import Path

from driver_helpers import SCRIPTS, DriverBase

sys.path.insert(0, str(SCRIPTS))
import driver  # noqa: E402
import runbox  # noqa: E402
import stations  # noqa: E402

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

    def calling(self, body):
        """A station that runs body(driver) once, then stops the driver as done."""
        def station(d):
            body(d)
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


if __name__ == "__main__":
    unittest.main()
