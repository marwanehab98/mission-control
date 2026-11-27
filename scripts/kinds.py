"""The kinds of worker the scripts start, as plain data: one entry for each kind.

Usage: not run by itself. costs.py imports it and builds the cost report's role table from KINDS.

The loop scripts keep their own calls and literals, so nothing here changes how a worker is started: the table
describes the workers they start, and tests/test_kinds.py checks it against a recorded run and the template files. A
new kind of worker needs a template in references/templates/, an entry here and the call that starts it.

Each Kind has:
  name       what the table calls the kind
  template   the first of `templates`, or None when no file is the main one
  templates  every file in references/templates/ that the kind uses
  access     "full" for a worker that edits and commits; "read" for one that may write only under the run folder and
             in the folders its launch adds
  worktree   "docs" or "impl": the worktree it works in
  tag        a regular expression, used with re.search on a worker's tag (the name on its lines in progress.log)
  cost_role  the cost report's row for the kind
"""
from collections import namedtuple

Kind = namedtuple("Kind", "name template templates access worktree tag cost_role")

# The order matters, because the cost report takes the first match. The fixed prefixes come before the task patterns,
# which accept any task id (01, F1, 01a). Resumed workers come last: the tag of the Flight Director's job named
# "resume" (director-resume-1) matches their pattern too.
KINDS = (
    Kind("director", "director-start.txt", ("director-start.txt",), "full", "docs", r"^director-", "Flight Director"),
    # One template for each design worker: preflight check, Range Safety review, lens and plan review.
    Kind("design-review", None, ("preflight-check.txt", "range-safety.txt", "lens.txt", "plan-review.txt"), "read",
         "docs", r"^(preflight-check|safety|lens|plan-review)-\d+$", "Range Safety and design reviews"),
    Kind("final-review", "final-review.txt", ("final-review.txt",), "read", "impl", r"^final-review-\d+$",
         "Final review"),
    Kind("drift", "drift.txt", ("drift.txt",), "read", "impl", r"^drift-\d+$", "Drift check"),
    Kind("probe", "probe.txt", ("probe.txt",), "read", "docs", r"^probe-", "Test launches"),
    # The first round's spec, then the specs for fix rounds, commit rounds and escalation attempts.
    Kind("crew", "implement.txt", ("implement.txt", "fix.txt", "commit-uncommitted.txt", "escalate.txt"), "full",
         "impl", r"^[A-Za-z0-9][A-Za-z0-9_-]*-(implement|fix-\d+|commit-\d+|attempt\d+)$", "Crew"),
    # Stage 1, then Stage 2.
    Kind("review", "spec-review.txt", ("spec-review.txt", "quality-review.txt"), "read", "impl",
         r"^[A-Za-z0-9][A-Za-z0-9_-]*-s[12]-\d+$", "Task reviewers"),
    # No template: common.py's try_resume gives the tag <harness>-resume to a conversation that is resumed with plain
    # text and no label.
    Kind("resumed", None, (), "full", "impl", r"-resume(-\d+)?$", "Resumed workers"),
)

# Files in references/templates/ that are parts of a spec, not a kind's own template. director-job.txt is the
# follow-up that gives a running Flight Director its next job. handoff.txt is listed before the file exists.
FRAGMENTS = ("re-review.txt", "director-job.txt", "handoff.txt")
