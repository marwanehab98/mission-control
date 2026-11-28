"""The stations the driver tests give a driver through its test seam: MISSION_CONTROL_TEST_STATIONS names this file,
and Driver.run runs it with the driver module as `driver` (see driver.py). A test picks the first one with STEP.

Each station adds its name to <RUN_DIR>/test-trace.log as it starts, so a test can see which ran, and can wait until
one has got to its sleep.

  t        one fake worker (label t-worker); then STEP is t2
  t2       one fake worker (label t2-worker); then the driver stops, done
  sleep    one fake worker that sleeps TEST_SLEEP seconds (default 60); then the driver stops, done
  idle     sleeps TEST_SLEEP seconds with no worker, changing nothing; then the driver stops, done
  report   writes <RUN_DIR>/reported; then the driver stops, done. With TEST_REPORT_WORKS set it runs one worker
           first; with TEST_REPORT_TURNS=<n> it returns n-1 times before it stops
  read     waits for a new request, reads the inbox and sleeps, so a test can kill a driver that has read a request
           and not yet acted on it
  done     the driver stops, done
"""
import json
import os
import time
from pathlib import Path

import common
import runbox

driver = driver  # noqa: F821 - given by the test seam (runpy's init_globals)


def trace(d, line):
    with (d.run_dir / "test-trace.log").open("a", encoding="utf-8") as f:
        f.write(f"{line}\n")


def sleep_seconds(d):
    return float(d.state().get("TEST_SLEEP", "60"))


def work(d, label):
    """One worker on the run's Crew pick, called as a loop calls one; its result is saved to results/<label>.md."""
    r = d.state()

    def body(events):
        result = common.WorkerRunner(r).run(f"Test work: {label}.", pair=r.need("ROLE_CREW"), worktree=r.impl,
                                            label=label)
        common.save_body(result[2] or result[1], r.run_dir / "results" / f"{label}.md")
        return (0 if result[0] == "done" else common.ERROR), " ".join(result[:2])

    code, line, _ = common.call(body)
    if code != 0:
        d.emit("ERROR", line.removeprefix("ERROR "))
        raise driver.Stop("error")


def station_t(d):
    trace(d, "t")
    work(d, "t-worker")
    d.state().set(STEP="t2")


def station_t2(d):
    trace(d, "t2")
    work(d, "t2-worker")
    raise driver.Stop("done")


def sleeping_worker(d):
    trace(d, "sleep")
    world = Path(os.environ["FAKE_AGY_WORLD"])
    scripted = json.loads(world.read_text(encoding="utf-8"))
    # The fake takes the first behaviour in its world, so this call's goes in front of any the test queued.
    scripted["behaviors"].insert(0, {"do": "response", "text": "slept\n", "sleep": sleep_seconds(d)})
    world.write_text(json.dumps(scripted), encoding="utf-8")
    work(d, "sleep-worker")
    raise driver.Stop("done")


def idle(d):
    trace(d, "idle")
    time.sleep(sleep_seconds(d))
    raise driver.Stop("done")


def done(d):
    trace(d, "done")
    raise driver.Stop("done")


def report(d):
    trace(d, "report")
    if d.state().get("TEST_REPORT_WORKS"):
        work(d, "report-worker")
    turns = int(d.state().get("TEST_REPORT_TURNS", "1"))
    if turns > 1:
        d.state().set(TEST_REPORT_TURNS=turns - 1)
        return
    (d.run_dir / "reported").write_text("reported\n", encoding="utf-8")
    raise driver.Stop("done")


def read_then_sleep(d):
    deadline = time.monotonic() + 20
    while not runbox.inbox_after(d.run_dir, int(d.state().get("INBOX_POS", "0"))):
        if time.monotonic() > deadline:
            raise driver.Stop("error", "no new request came")
        time.sleep(0.05)
    d.read_inbox()
    trace(d, "read")
    time.sleep(sleep_seconds(d))


driver.STATIONS.update({"t": station_t, "t2": station_t2, "sleep": sleeping_worker, "idle": idle, "report": report,
                        "done": done, "read": read_then_sleep})
