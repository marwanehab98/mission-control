"""The Adapter base class and the helpers every harness adapter shares.

Each harness lives in its own module (harness_<name>.py) that imports this one, never harnesses.py: harnesses.py
imports the adapters to build ADAPTERS, so the base cannot live there without a circular import.
A module is not run; harnesses.py re-exports every name here.
"""
import json
import os
import re
import shlex
import shutil
from collections import namedtuple
from pathlib import Path


# The one line that reports a usage limit (at most 800 characters) and when it resets: epoch seconds as a float, or
# None when unknown.
UsageLimit = namedtuple("UsageLimit", "line resets_at")

USAGE_RESET_MAX = 8 * 86400  # seconds; a reset time further ahead than this counts as unknown

# A bare 429 or "quota" turns up in ordinary text (token counts, code under review), so both need a word of error
# context next to them, in either order ("quota reached", "out of quota", "got 429 from the API", "Error: 429").
_429_CTX = r"(?:rate|limit|too many|resource|api|request|response|status|code|error|http)"
# Every alternative the plugin has matched as a usage limit; each adapter starts from these so none is lost.
COMMON_USAGE_PATTERNS = (
    r"usageLimitReached|usage\s*limit|rate[_\s]*limit|resource_exhausted",
    r"quota\s+(?:exceeded|exhausted|reached|limit)",
    r"(?:exceeded|exhausted|insufficient|reached|out\s+of|over)\s+(?:\w+\s+){0,2}quota",
    rf"\b{_429_CTX}[^\n]{{0,12}}?\b429\b|\b429\b[^\n]{{0,12}}?\b{_429_CTX}",
    r"5-hour limit|overloaded_error|hit your limit|out of extra usage|credit balance is too low",
)


def _as_text(val):
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, (dict, list)):
        return json.dumps(val)
    return str(val)



def _on(val):
    """Whether an environment switch is set to something other than empty, 0 or false."""
    return str(val or "").strip().lower() not in ("", "0", "false")


def _summarize_tool_args(info, limit=80):
    """Return a short single-line summary of a tool call's arguments, or ''."""
    if isinstance(info, str):
        s = " ".join(info.split())
        return (s[: limit - 3] + "...") if len(s) > limit else s
    if not isinstance(info, dict):
        return ""
    for key in ("command", "CommandLine", "file_path", "TargetFile", "AbsolutePath", "Path", "path", "pattern", "query",
                "url", "description"):
        val = info.get(key)
        if isinstance(val, str) and val.strip():
            s = " ".join(val.split())
            return (s[: limit - 3] + "...") if len(s) > limit else s
    return ""


# Git subcommands a read-only Claude worker may run (reviewers read the task's diff and history). Not grep: its
# -O<pager> runs a program even bundled behind other flags (`git grep -nO<cmd>`, verified live), which no rule
# pattern can single out; the Grep tool searches the tree.
READ_ONLY_GIT = ["diff", "log", "show", "status", "rev-parse", "ls-files", "blame"]


def _one_line(text, limit):
    s = " ".join(_as_text(text).split())
    return (s[: limit - 3] + "...") if len(s) > limit else s


def _block_text(content):
    """Plain text of a tool_result's content (a string, or a list of {type: text, text} blocks)."""
    if isinstance(content, list):
        return " ".join(_as_text(c.get("text")) if isinstance(c, dict) else _as_text(c) for c in content)
    return _as_text(content)


def _todo_summary(info):
    """'todo 2/5 done, now: <the in-progress item>' from a TodoWrite call's input."""
    todos = info.get("todos") if isinstance(info, dict) else None
    if not isinstance(todos, list) or not todos:
        return "todo updated"
    done = sum(1 for t in todos if isinstance(t, dict) and t.get("status") == "completed")
    now = next((t.get("activeForm") or t.get("content") for t in todos
                if isinstance(t, dict) and t.get("status") == "in_progress"), "")
    return f"todo {done}/{len(todos)} done" + (f", now: {_one_line(now, 80)}" if now else "")


# Characters a path in a Claude permission rule must not contain: "(" or ")" could end the rule early inside the
# comma-joined --allowedTools value and turn what follows into a rule of its own (a bare "Bash"); "*", "?", "[" and
# "]" are wildcards in rule patterns, so the rule would cover other paths; "\" escapes, and control characters
# (newline, tab) split the value. Commas and spaces inside the parentheses are kept (verified live 2026-11-24, 2.1.331).
_RULE_UNSAFE = re.compile(r"[()*?\[\]\\\x00-\x1f\x7f]")


def _shell_spellings(path):
    """The ways a worker writes path in a shell command that a Claude Code Bash rule can name. Rules match the
    command's literal text (verified live 2026-11-24, 2.1.331): `git -C "/a b/r" log` matches only a rule written
    with the same double quotes, `git -C '/a b/r' log` only one with single quotes, and a backslash-escaped
    `/a\\ b/r` matches no rule at all. So every path gets its double- and single-quoted forms (each only when the
    shell would take it literally: no " $ ` ! inside double quotes, no ' inside single quotes), and one that needs
    no quoting also its bare form, first: a worker may quote a plain path too (`git -C "/repo" diff`). A path with a
    _RULE_UNSAFE character gets none: such a worker cannot use `git -C` on it (backslash-escaped spellings are never
    allowed either)."""
    if _RULE_UNSAFE.search(path):
        return []
    return (([path] if shlex.quote(path) == path else [])
            + ([f'"{path}"'] if not re.search(r'["$`!]', path) else []) + ([f"'{path}'"] if "'" not in path else []))


def _git_dir_spellings(d, workdir):
    """How a worker may name git dir d after `git -C`: as given and resolved, and, when d is the worker's folder or
    lies under it, relative to that folder (`.`, `api`, `./api`). A relative d is taken from workdir, never from
    this process's cwd."""
    base = Path(workdir).resolve() if workdir else None
    p = Path(d)
    if not p.is_absolute():
        if base is None:
            return []
        p = base / p
    full = p.resolve()
    forms = [str(d)] if Path(d).is_absolute() else []
    forms.append(str(full))
    if base is not None and full.is_relative_to(base):
        rel = full.relative_to(base).as_posix()
        forms += ["."] if rel == "." else [rel, f"./{rel}"]
    return forms



class Adapter:
    name = binary = ""
    # The methods every adapter must define itself (tests/test_harness_contract.py names any that is missing).
    REQUIRED = ("auth_evidence", "models", "plugins", "mcp", "user_skill_dirs", "skill_roots", "permission_args",
                "read_sandbox", "is_envelope", "extract_envelope")
    # Environment variables a read-only worker of this harness keeps (common.worker_env drops the rest, and another
    # harness's variables too): regular-expression strings matched against the variable's name.
    env_keep = ()
    # Pairs (switch variable name, regular-expression string): when the switch is set to something other than empty,
    # 0 or false, the variables matching the expression are kept too (a cloud provider's credentials).
    provider_env = ()
    # True when a resumed conversation's result reports the whole conversation's usage so far, not the turn's.
    cumulative_usage = False
    # True when a resumed conversation's result reports the whole conversation's cost so far (total_cost_usd), not
    # the turn's; its tokens, turns and time may still be the turn's own (cumulative_usage).
    cumulative_cost = False
    # Environment variables every worker of this harness gets on top of worker_env (they win over the user's).
    extra_env = {}
    styles = []
    version_cmd = ["--version"]
    auth_cmd = None  # the command that reports how the CLI is signed in, for a CLI that has one
    # Whether this harness's terms let another harness's session run it as a worker while it is signed in with OAuth
    # (auth "oauth"): True or False, declared by every adapter (tests/test_harness_contract.py). roles.py warns about
    # a pick that needs it and is not True, and the user decides whether to go on. terms_url and terms_note are the
    # terms and the one line about them that the warning quotes.
    cross_harness_oauth = None
    terms_url = ""
    terms_note = ""
    # What marks a session of this harness, for session_evidence: the executable names of its CLI as an ancestor
    # process, and the variables the CLI itself sets for the commands it runs (never ones a user sets to configure
    # it, which are there in any shell).
    session_procs = ()
    session_env = ()
    exe_state_key = ""
    resume_flag = ""
    json_output_args = ["--output-format", "json"]
    stream_output_args = ["--output-format", "stream-json"]
    # Regular-expression strings (matched case-insensitively) that mark a message as a usage limit.
    usage_patterns = COMMON_USAGE_PATTERNS

    def __init__(self, runner, home, env=None):
        self.runner, self.home = runner, Path(home)
        self.env = os.environ if env is None else env
        self._cache = {}

    def run(self, *args):
        if args not in self._cache:
            self._cache[args] = self.runner([self.binary, *args])
        return self._cache[args]

    def find(self):
        if not getattr(self.runner, "fixtures", False) and not shutil.which(self.binary):
            return None
        rc, out = self.run(*self.version_cmd)
        if rc != 0:
            return None
        m = re.search(r"\d+(?:\.\d+)+", out)
        return {"binary": self.binary, "version": m.group(0) if m else out.strip()}

    def auth_evidence(self):
        """(how, why): how this harness is signed in, from what its workers will get, and what showed it. how is
        "oauth" (an account sign-in, such as a subscription), "api-key", or "cloud" (a cloud provider's
        credentials); the catalog records both (auth, auth_why). When nothing settles it, the answer is "oauth",
        the one roles.py may warn about, and why says that it was assumed."""
        raise NotImplementedError

    def auth(self):
        return self.auth_evidence()[0]

    def models(self):
        raise NotImplementedError

    def broken_reason(self):
        """Why this harness cannot be used although its CLI is there, or None (detect then judges by the model list)."""
        return None

    def raw_models(self):
        return self.run(*self.models_cmd)[1]

    def plugins(self):
        raise NotImplementedError

    def mcp(self):
        raise NotImplementedError

    def user_skill_dirs(self):
        """The folders a user puts skills in by hand (plugin skill folders come on top in skill_roots)."""
        raise NotImplementedError

    def skill_roots(self):
        raise NotImplementedError

    def skills(self):
        found = {}
        for root in self.skill_roots():
            for f in sorted(root.glob("*/SKILL.md")):
                found.setdefault(f.parent.name, str(f.parent))
        return found

    @classmethod
    def permission_args(cls, access, write_dirs=(), git_dirs=(), workdir=None, mcp=False):
        """CLI permission flags for a worker. access is "full" (crew, flight director: edits and commands
        in their worktree; mcp=True keeps the user's MCP servers, for the flight director only) or "read"
        (reviewers, design workers, probes), which may also write files only under write_dirs (its output file) and run read-only git in git_dirs (its worktree and the run's repo worktrees;
        workdir is the folder it runs in, for the relative spellings of those under it).
        Each harness defines its read-only profile; check-tree.sh also voids any worktree change afterwards."""
        raise NotImplementedError

    def read_sandbox(self):
        """Whether this harness version has the flags permission_args uses (recorded in the catalog as
        read_sandbox; roles.py and validate_meta.py refuse a harness without them)."""
        raise NotImplementedError

    @classmethod
    def build_exec_cmd(cls, exe, prompt, args, conversation_id=None, stream=True, access="full", write_dirs=(),
                       git_dirs=(), workdir=None, mcp=False):
        fmt_args = cls.stream_output_args if stream else cls.json_output_args
        cmd = [exe, "-p", prompt, *fmt_args, *cls.permission_args(access, write_dirs, git_dirs, workdir, mcp), *args]
        if conversation_id:
            cmd += [cls.resume_flag, conversation_id]
        return cmd

    @classmethod
    def is_envelope(cls, data):
        raise NotImplementedError

    @classmethod
    def extract_envelope(cls, data, returncode, exe, conversation_id=None, raw_err=""):
        raise NotImplementedError

    @classmethod
    def parse_stream_event(cls, data, acc=None):
        """Parse one NDJSON event object. Return (progress_summary_or_None, final_envelope_or_None). acc is a
        dict kept for one worker run, for harnesses that stream a message in pieces. An adapter sets acc["active"]
        on every event except those it knows are not the worker at work (exec_prompt's silence limit counts the
        active ones, and results: an event a CLI update adds counts, so it cannot make a busy worker look stuck), and
        acc["conversation_id"] to the conversation the stream names."""
        if cls.is_envelope(data):
            return None, data
        return None, None

    @classmethod
    def usage_limit(cls, text, now, rate_event=None, overload_retry=300):
        """A UsageLimit when text reports a usage limit, else None. line is the one line of text that reports it
        (at most 800 characters). now is epoch seconds; rate_event is the latest rate_limit_info the worker's
        stream carried; overload_retry is the seconds after which an overloaded service is retried. The caller
        passes these in because this module cannot import common.py (common.py imports the adapters)."""
        text = _as_text(text)
        m = re.search("|".join(f"(?:{p})" for p in cls.usage_patterns), text, re.I)
        if not m:
            return None
        begin = text.rfind("\n", 0, m.start()) + 1
        end = text.find("\n", m.end())
        line = _one_line(text[begin:None if end < 0 else end], 800)
        at = cls.reset_time(text, now, rate_event, overload_retry)
        # A time not after now is stale, and one over 8 days ahead is more likely a misread than a real reset.
        if at is not None and not now < at <= now + USAGE_RESET_MAX:
            at = None
        return UsageLimit(line, at)

    @classmethod
    def reset_time(cls, text, now, rate_event, overload_retry):
        """When the limit text reports resets, as epoch seconds, or None when no form this adapter reads is there.
        An adapter overrides this; usage_limit checks the result against the allowed range."""
        return None

    @classmethod
    def parse_stderr_line(cls, line, acc):
        """A stderr line, for what it says about the worker's state: an adapter sets acc["waiting"] while the
        worker has ended its turn with no result and waits on background commands (exec_prompt then applies the
        longer wait limit instead of the silence limit)."""
