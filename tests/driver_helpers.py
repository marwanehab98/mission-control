"""Shared fixtures for the driver tests: helpers.Base plus what a driver needs, and ways to run one.

DriverBase.setUp gives the run an execution-phase state that a driver of this version started (STATE_VERSION) at
STEP "t" (a station of tests/stations_for_tests.py, which
MISSION_CONTROL_TEST_STATIONS loads into every driver), a relay folder and a logs folder, a recorded launch style for
every pair (a driver launches only probed pairs) and the harness versions they were probed under, the fake CLI's
world in the environment and a fresh listener beat.
Whatever a test leaves running on the run (drivers and decks started in the background, a killed driver's worker) is
stopped when the test ends.
"""
import contextlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import unittest.mock
from pathlib import Path

import helpers
from helpers import FAKE, META, SKILL, sh

SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
import common  # noqa: E402
import driver  # noqa: E402
import probe  # noqa: E402
import runbox  # noqa: E402
from pairs import Pair, pair_key, parse_pair  # noqa: E402

AUTOPILOT = SCRIPTS / "autopilot.py"
DECK = SKILL / "animation" / "play.py"
STATIONS = SKILL / "tests" / "stations_for_tests.py"

# Stands in for a driver, one on its way out, or a command's look at the lock (a shared flock, which turns a driver's
# exclusive one away all the same): it takes the run's lock file, says so, and lets go after the seconds given (or
# when it is killed).
HOLD_LOCK = """
import fcntl, sys, time
fh = open(sys.argv[1], "a+")
fcntl.flock(fh, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(float(sys.argv[2]))
"""

# Stands in for a script that holds the run: it takes the run as a driver does, says so, and holds it until its input
# closes or it is killed.
HOLD_RUN = """
import sys
sys.path.insert(0, sys.argv[1])
import common
with common.hold_run(sys.argv[2]):
    print("held", flush=True)
    sys.stdin.read()
"""


class DriverBase(helpers.Base):
    def setUp(self):
        super().setUp()
        # The fake runs as a child of its wrapper script, which does not exec it: so a worker's command line names
        # the executable the state records, as a real CLI's does, and a driver finds an orphaned one
        # (reap_orphan_worker).
        agy = self.tmp / "fake-agy"
        agy.write_text(f"#!/bin/sh\n{shlex.quote(sys.executable)} -I {shlex.quote(str(FAKE))} \"$@\"\nexit $?\n",
                       encoding="utf-8")
        relay = self.run_dir / "relay"
        relay.mkdir()
        (self.run_dir / "logs").mkdir()
        s = self.st()
        crew = parse_pair(s["ROLE_CREW"])
        pairs = [s["ROLE_DIRECTOR"], s["ROLE_SAFETY"], str(crew), str(Pair(crew.harness, crew.model, s["CREW_TOP"]))]
        for meta in sorted((self.docs / "tasks").glob("*.meta")):
            values = common.read_meta(meta)
            pairs += [values[k] for k in ("CREW", "REVIEW_1", "REVIEW_2") if values.get(k)]
        styles = {f"LAUNCH_STYLE_{pair_key(parse_pair(p))}": "slug" for p in pairs}
        # The harness versions those launches were made under, as probe.py records them: a driver that starts on a
        # run it adopts or that a session attached to test-launches again only when they changed.
        versions = probe.harness_versions(json.loads(Path(s["CATALOG"]).read_text(encoding="utf-8")))
        self.set_state(STATE_VERSION=driver.STATE_VERSION, PHASE="execution", STEP="t", RELAY_DIR=str(relay),
                       PROBE_HARNESS_VERSIONS=versions, **styles)
        env = unittest.mock.patch.dict(os.environ, {"FAKE_AGY_WORLD": str(self.world),
                                                    "MISSION_CONTROL_TEST_STATIONS": str(STATIONS)})
        env.start()
        self.addCleanup(env.stop)
        # A driver run in this process registers the test stations in the module: put the tables back afterwards.
        for table in (driver.STATIONS, driver.PROMPTS):
            self.addCleanup(self._restore, table, dict(table))
        self.addCleanup(self.stop_processes)
        runbox.beat(self.run_dir)

    @staticmethod
    def _restore(table, saved):
        table.clear()
        table.update(saved)

    # -- running a driver

    def drive(self, **driver_args):
        """Driver(self.state).run() in this process; what it printed is kept in self.output."""
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                return driver.Driver(self.state, **driver_args).run()
        finally:
            self.output = out.getvalue()

    def drive_process(self, *args):
        """autopilot.py drive --foreground in a process of its own, with this test's environment. Its output goes to
        the file at proc.output."""
        output = self.tmp / f"drive-{len(list(self.tmp.glob('drive-*.log')))}.log"
        with output.open("w", encoding="utf-8") as out:
            proc = subprocess.Popen([sys.executable, "-I", str(AUTOPILOT), "drive", "--state", str(self.state),
                                     "--foreground", *args], stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT)
        proc.output = output
        self.addCleanup(self._end, proc)
        return proc

    def autopilot(self, command, *args, env=None):
        """autopilot.py <command> --state <state> [args]: (exit code, last line, all lines)."""
        r = subprocess.run([sys.executable, "-I", str(AUTOPILOT), command, "--state", str(self.state), *args],
                           capture_output=True, text=True, env={**os.environ, **(env or {})}, timeout=60)
        lines = r.stdout.splitlines()
        self.assertTrue(lines, f"no output; exit {r.returncode}; stderr={r.stderr}")
        return r.returncode, lines[-1], lines

    def hold_the_run(self):
        """A process that holds the run, as a script running on it does; killed when the test ends."""
        proc = subprocess.Popen([sys.executable, "-I", "-c", HOLD_RUN, str(SCRIPTS), str(self.state)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self._end, proc)
        self.assertEqual(proc.stdout.readline(), "held\n")
        return proc

    def hold_lock(self, seconds=60, name=".driver.lock"):
        """A process holding this lock file of the run for this long; killed when the test ends."""
        proc = subprocess.Popen([sys.executable, "-I", "-c", HOLD_LOCK, str(self.run_dir / name), str(seconds)],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(self._end, proc)
        self.assertEqual(proc.stdout.readline(), "held\n")
        return proc

    @staticmethod
    def _end(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        for stream in (proc.stdin, proc.stdout):
            if stream:
                stream.close()

    def run_processes(self):
        """(pid, command line) of every driver and deck running on this run."""
        out = subprocess.run(["ps", "-A", "-ww", "-o", "pid=,command="], capture_output=True, text=True,
                             errors="replace").stdout
        folders = {str(self.run_dir), str(self.run_dir.resolve())}
        found = []
        for line in out.splitlines():
            pid, _, command = line.strip().partition(" ")
            # By the scripts' whole paths: the run folder's own path may hold their names (run_all.sh's temp folders
            # are named after the test modules).
            if any(str(s) in command for s in (AUTOPILOT, DECK)) and any(f in command for f in folders):
                found.append((int(pid), command.strip()))
        return found

    def stop_processes(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid, _ in self.run_processes():
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, sig)
            deadline = time.monotonic() + 5
            while self.run_processes() and time.monotonic() < deadline:
                time.sleep(0.1)
        common.reap_orphan_worker(self.state)

    def wait_until(self, condition, what, timeout=20):
        """Poll until condition() is true; fail naming what was waited for. A file being written reads as not yet."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                value = condition()
            except (OSError, ValueError):
                value = None
            if value:
                return value
            if time.monotonic() >= deadline:
                self.fail(f"timed out waiting for {what}")
            time.sleep(0.05)

    # -- the run

    def set_state(self, **kv):
        """Write the state as a script would; a None value removes the key."""
        common.Run(self.state).set(**kv)

    def clear_styles(self, *pairs):
        """Forget the recorded launch styles of these pairs, or of every pair: only an unrecorded pair is
        test-launched."""
        keys = [f"LAUNCH_STYLE_{pair_key(parse_pair(p))}" for p in pairs] or [
            k for k in self.st() if k.startswith("LAUNCH_STYLE_")]
        self.set_state(**{k: None for k in keys})

    def commit_plan(self, **values):
        """An approved plan, as the Flight Director commits it: flight-manifest.txt with every key Step 3 needs, the
        design, the decisions log and two task files (01 delivers AC-1, 02 AC-2; the design names the criteria of the
        tasks in TASKS), under plan/ in the docs worktree, which becomes the run's DOCS_DIR. values add or replace
        manifest keys (None leaves one out). Returns the manifest's path."""
        plan = self.docs_wt / "plan"
        (plan / "tasks").mkdir(parents=True, exist_ok=True)
        acs = " ".join(f"AC-{int(t)}" for t in str(values.get("TASKS") or "01 02").split())
        (plan / "design.md").write_text(f"# Design\n\nCriteria: {acs}.\n", encoding="utf-8")
        (plan / "decisions.md").write_text("none\n", encoding="utf-8")
        for tid, acs in (("01", "AC-1"), ("02", "AC-2")):
            (plan / "tasks" / f"{tid}.md").write_text(f"Task {tid}\nObservable Acceptance: delivers {acs}\n",
                                                      encoding="utf-8")
            (plan / "tasks" / f"{tid}.meta").write_text(META.format(title=f"Task {tid}", acs=acs, extra=""),
                                                        encoding="utf-8")
            (plan / "tasks" / f"{tid}-summary.md").write_text(f"Summary {tid}\n", encoding="utf-8")
            (plan / "tasks" / f"{tid}-decisions.md").write_text("none\n", encoding="utf-8")
        keys = {"FEATURE_BRANCH": "mission-feature", "VERIFY_1": "test ! -e BROKEN",
                "DESIGN_FILE": str(plan / "design.md"), "DECISIONS_LOG": str(plan / "decisions.md"), "TASKS": "01 02",
                "GROUND_CREW_PAIR": "antigravity:small@high", **values}
        manifest = plan / "flight-manifest.txt"
        manifest.write_text("".join(f"{k}={v}\n" for k, v in keys.items() if v is not None), encoding="utf-8")
        sh("git", "-C", str(self.docs_wt), "add", "plan")
        sh("git", "-C", str(self.docs_wt), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "plan")
        self.set_state(DOCS_DIR=str(plan))
        return manifest

    def outbox(self):
        return runbox.outbox_after(self.run_dir, 0)

    def items(self):
        """The outbox as [(kind, args)]."""
        return [(r["kind"], r["args"]) for r in self.outbox()]

    def inbox(self):
        return runbox.inbox_after(self.run_dir, 0)

    def answer(self, kind, *args):
        """A request that answers the open question, as autopilot.py reply writes one; returns its number."""
        question = driver.open_question(self.run_dir)
        self.assertIsNotNone(question, "no question is open")
        return runbox.request(self.run_dir, kind, args, session="test", answers=question["n"])

    def record(self):
        return runbox.read_driver(self.run_dir)

    def stopped(self):
        """(state, reason) of driver.json."""
        record = self.record() or {}
        return record.get("state"), record.get("reason")

    def progress(self):
        log = self.run_dir / "progress.log"
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def trace(self):
        """The test stations that ran, in order."""
        log = self.run_dir / "test-trace.log"
        return log.read_text(encoding="utf-8").split() if log.exists() else []
