"""The kinds of worker the scripts start, as plain data: one entry for each kind.

Usage: not run by itself. costs.py imports it and builds the cost report's role table from KINDS.

The loop scripts keep their own calls and literals, so nothing here changes how a worker is started: the table
describes the workers they start.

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
    Kind("director", None, (), "full", "docs", r"^director-", "Flight Director"),
    Kind("design-review", None, (), "read", "docs", r"^(preflight-check|safety|lens|plan-review)-\d+$",
         "Range Safety and design reviews"),
    Kind("final-review", None, (), "read", "impl", r"^final-review-\d+$", "Final review"),
    Kind("drift", None, (), "read", "impl", r"^drift-\d+$", "Drift check"),
    Kind("probe", None, (), "read", "docs", r"^probe-", "Test launches"),
    Kind("crew", None, (), "full", "impl",
         r"^[A-Za-z0-9][A-Za-z0-9_-]*-(implement|fix-\d+|commit-\d+|attempt\d+)$", "Crew"),
    Kind("review", None, (), "read", "impl", r"^[A-Za-z0-9][A-Za-z0-9_-]*-s[12]-\d+$", "Task reviewers"),
    Kind("resumed", None, (), "full", "impl", r"-resume(-\d+)?$", "Resumed workers"),
)
