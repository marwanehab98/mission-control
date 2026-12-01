"""Where cues come from: a recorded progress.log (replay), a live one (follow), or a scripted demo."""
import json
from pathlib import Path

from cues import Cue, parse_line, parse_lines, task_ids  # cues puts scripts/ on sys.path
import runbox  # noqa: E402 - standard library only, and it only reads here

GAP_CAP = 1.2    # seconds: the longest pause a replay keeps between two cues, before --speed


def replay_schedule(lines, speed=1.0, cap=GAP_CAP):
    """[(seconds from start, cue)]: each real gap between cues is capped at `cap`, then divided by speed. The last
    entry is an "end" cue, so the replay lands."""
    cues = parse_lines(lines)
    out, at, prev = [], 1.0, None
    for c in cues:
        if prev is not None:
            gap = c.stamp - prev
            if gap < 0:          # past midnight
                gap += 86400
            at += min(gap, cap) / max(speed, 0.01)
        out.append((at, c))
        prev = c.stamp
    out.append((at + 1.0, Cue("end")))
    return out


def demo_schedule():
    """Every scene in run order, without a log: design, reviews, three tasks (a miss, a hit), landing."""
    steps = [
        (1.0, Cue("director", None, "start")),
        (5.5, Cue("director_done", None, "start", True)),
        (2.0, Cue("design_review", None, "safety")),
        (5.0, Cue("design_result", None, "safety", False)),
        (2.5, Cue("director", None, "safety-done")),
        (5.0, Cue("design_review", None, "safety")),
        (5.0, Cue("design_result", None, "safety", True)),
        (2.5, Cue("probe", None, "claude:opus@high")),
        (2.5, Cue("impl", "01", "impl")),
        (8.0, Cue("settled", "01", "impl", True)),
        (1.0, Cue("gate", "01", None, True)),
        (1.2, Cue("review", "01", 1)),
        (1.5, Cue("verdict", "01", 1, True)),
        (1.2, Cue("review", "01", 2)),
        (1.5, Cue("verdict", "01", 2, True)),
        (1.5, Cue("merged", "01")),
        (3.5, Cue("impl", "02", "impl")),
        (4.0, Cue("settled", "02", "impl", True)),
        (1.0, Cue("gate", "02", None, False)),
        (3.0, Cue("impl", "02", "fix")),
        (2.0, Cue("settled", "02", "fix", True)),
        (1.0, Cue("gate", "02", None, True)),
        (1.2, Cue("review", "02", 1)),
        (1.5, Cue("verdict", "02", 1, True)),
        (1.2, Cue("review", "02", 2)),
        (1.5, Cue("verdict", "02", 2, True)),
        (1.5, Cue("merged", "02")),
        (3.5, Cue("impl", "03", "impl")),
        (4.0, Cue("settled", "03", "impl", False)),
        (2.8, Cue("escalation", "03", 1)),
        (3.0, Cue("director", None, "escalate")),
        (1.5, Cue("escalation_start", "03", 1)),
        (1.0, Cue("impl", "03", "impl")),
        (4.0, Cue("settled", "03", "impl", True)),
        (1.0, Cue("gate", "03", None, True)),
        (1.2, Cue("review", "03", 1)),
        (1.5, Cue("verdict", "03", 1, True)),
        (1.2, Cue("review", "03", 2)),
        (1.5, Cue("verdict", "03", 2, True)),
        (1.5, Cue("merged", "03")),
        (4.0, Cue("final", None, 1)),
        (4.0, Cue("final_verdict", None, 1, True)),
        (2.0, Cue("verify", None, 1, True)),
        (2.0, Cue("drift")),
        (3.0, Cue("drift_result", None, None, True)),
        (2.0, Cue("director", None, "pr")),
        (9.0, Cue("director", None, "report")),
        (3.0, Cue("end")),
    ]
    out, at = [], 0.0
    for gap, cue in steps:
        at += gap
        out.append((at, cue))
    return out


class Follower:
    """Tails a live progress.log: whole lines only, from where the last poll stopped; starts over if the file
    shrinks (a new run in the same place)."""

    def __init__(self, path):
        self.path = Path(path)
        self.offset = 0
        self.rest = b""

    def read_lines(self):
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.offset:
            self.offset, self.rest = 0, b""
        if size == self.offset:
            return []
        with self.path.open("rb") as f:
            f.seek(self.offset)
            data = f.read(size - self.offset)
        self.offset += len(data)
        data = self.rest + data
        end = data.rfind(b"\n")
        if end < 0:
            self.rest = data
            return []
        self.rest = data[end + 1:]
        return data[:end + 1].decode("utf-8", errors="replace").splitlines()

    def poll(self):
        return [c for c in (parse_line(ln) for ln in self.read_lines()) if c is not None]

    def waiting_on_user(self):
        """True while the run waits for the user, as the run folder (next to progress.log) says: the state's
        WAITING_ON=user, which the driver sets for a Flight Director's relay, or a question the driver asked that no
        answer in the inbox has answered yet. The driver asks some itself (after a crash, a lost Flight Director, a
        usage limit) without that mark, and the deck never sets it: a view writes nothing to the run."""
        try:
            state = json.loads((self.path.parent / "state.json").read_text(encoding="utf-8"))
            if state.get("WAITING_ON") == "user":
                return True
        except (OSError, ValueError, AttributeError):
            pass
        return self._question_open()

    def _question_open(self):
        """Whether the newest outbox item that awaits an answer has none, as driver.open_question decides it (that
        module is the driver itself, too much to load for a view)."""
        run_dir = self.path.parent
        try:
            question = next((i for i in reversed(runbox.outbox_after(run_dir, 0)) if i.get("awaits")), None)
            return question is not None and runbox.answer_for(run_dir, question["n"]) is None
        except (runbox.BadRecord, OSError, KeyError):
            return False

    def planned_ids(self):
        """Task ids of the plan, in its order: TASKS in the run's state.json, once the run has a plan."""
        try:
            tasks = json.loads((self.path.parent / "state.json").read_text(encoding="utf-8")).get("TASKS")
        except (OSError, ValueError, AttributeError):
            return []
        return tasks.split() if isinstance(tasks, str) else []

    def queued_ids(self):
        """Task ids in the run's queue.txt (next to progress.log), when there is one: what is left of the plan."""
        try:
            return (self.path.parent / "queue.txt").read_text(encoding="utf-8").split()
        except OSError:
            return []


def known_ids(lines):
    return task_ids(parse_lines(lines))
