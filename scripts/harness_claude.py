"""Adapter for Claude Code (the `claude` CLI): the commands it is asked, its permission flags and its stream format.
A module is not run; harnesses.py registers the class in ADAPTERS.
"""
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script dir from sys.path
from harness_base import COMMON_USAGE_PATTERNS, USAGE_RESET_MAX  # noqa: E402
from harness_base import (Adapter, READ_ONLY_GIT, _RULE_UNSAFE, _as_text, _block_text, _git_dir_spellings,  # noqa: E402,F401
                          _on, _one_line, _shell_spellings, _summarize_tool_args, _todo_summary)
from pairs import EFFORTS  # noqa: E402


class ClaudeAdapter(Adapter):
    name, binary = "claude", "claude"
    # Live 2026-11-26 (2.1.330, desktop app): the Bash tool's shell is a child of the `claude` process and has both
    # variables. The variables also cover an install whose process is named after its runtime (node).
    session_procs = ("claude",)
    session_env = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
    # Read 2026-12-01: the Consumer Terms (section 3, item 7) bar access "through automated or non-human means,
    # whether through a bot, script, or otherwise" except with an Anthropic API key or "where we otherwise explicitly
    # permit it". Claude Code's legal page lets an end user sign in to the unmodified binary with their own
    # subscription, but grants no permission for another harness to run it; the Usage Policy bars "services that
    # route requests through consumer subscriptions". No text names this case, so it is not declared allowed.
    cross_harness_oauth = False
    terms_url = "https://www.anthropic.com/legal/consumer-terms"
    terms_note = ("Claude consumer terms (section 3) bar scripted access without an API key unless Anthropic explicitly "
                  "permits it, and no permission covers another harness driving Claude Code")
    env_keep = (r"^ANTHROPIC_", r"^CLAUDE_", r"^CLAUDECODE$")
    provider_env = (("CLAUDE_CODE_USE_BEDROCK", r"^AWS_"),
                    ("CLAUDE_CODE_USE_VERTEX", r"^(GOOGLE_|GCLOUD_|CLOUDSDK_|CLOUD_ML_|VERTEX_)"),
                    ("CLAUDE_CODE_USE_FOUNDRY", r"^AZURE_"))
    styles = ["flag"]
    models_cmd = ("--help",)
    auth_cmd = ("auth", "status")
    exe_state_key = "CLAUDE"
    resume_flag = "--resume"
    stream_output_args = ["--output-format", "stream-json", "--verbose"]
    # Live 2026-11-24 (2.1.331): three calls on one conversation (the first, then twice --resume) reported
    # total_cost_usd 0.00378, 0.00695, 0.00736 while num_turns, duration_ms and usage were each call's own.
    cumulative_cost = True
    # A worker must not read or write the user's saved memory (~/.claude/projects/<project>/memory): a reviewer
    # once quoted a memory from an unrelated ticket over the run's own decisions. The variable turns auto-memory off
    # whatever the settings say (a settings key, autoMemoryEnabled, would lose to the variable set to 0). Verified
    # live 2026-11-24, 2.1.331: a worker that named a word from the project's MEMORY.md without it did not with it,
    # and wrote no memory file; CLAUDE.md discovery runs the same with it (its own switch is
    # CLAUDE_CODE_DISABLE_CLAUDE_MDS).
    extra_env = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    # Read-only workers get no general shell and no network: reading, writing only under write_dirs (their
    # output file), subagents and skills for the review swarms, and read-only git. Anything else is denied
    # without a prompt (dontAsk). check-tree.sh still voids any change to the worktree.
    # Verified live: `git diff | head` matches; a redirect into a file (`git diff > f`), `git push`, `$(...)` and
    # `cd x && ...` are denied. A `*` in a rule spans words, so `git -C` is allowed only with the worker's own repo
    # paths (permission_args): `git -C * diff *` also let `git -C . update-ref -m diff ...` run (live, 2.1.331). The
    # allowed subcommands' own options that write files or run programs are denied (READ_ONLY_DENY; deny beats allow).
    READ_ONLY_TOOLS = ["Read", "Grep", "Glob", "LS", "NotebookRead", "TodoWrite", "Task", "Agent", "Skill",
                       *[f"Bash(git {c} *)" for c in READ_ONLY_GIT],
                       "Bash(head *)", "Bash(tail *)", "Bash(wc *)"]
    # Config on the command line (-c, --config-env: diff.external, core.pager ... run commands); --output writes a
    # file (diff, log, show; git takes no shorter spelling); --ext-diff and --textconv run configured programs;
    # git grep -O / --open-files-in-pager (or any prefix down to --op) runs its argument as the pager.
    READ_ONLY_DENY = ["Bash(git -c *)", "Bash(git -C * -c *)", "Bash(git *--config-env*)",
                      "Bash(git * --out*)", "Bash(git * --ext*)", "Bash(git * --textc*)",
                      "Bash(git * -O*)", "Bash(git * --op*)"]

    # Events that are not the worker at work, for the silence limit: background command updates, hooks, summaries
    # after a result, rate-limit notices and API retries (a CLI retrying forever is stuck, not busy), and a tool's
    # heartbeat (tool_progress with heartbeat: true, every 30 s while a tool runs, whether or not it gets anywhere).
    # Checked against a live stream (tests/fixtures/harness/claude_stream.ndjson, 2.1.331, 2026-11-25): a 75 s
    # foreground Bash call gave only heartbeats; thinking gives thinking_tokens events (work); a foreground
    # subagent's messages come with parent_tool_use_id (work), its Bash calls without heartbeats. A foreground
    # command is bounded by Claude Code's own Bash timeout (10 minutes at most by default), below the silence limit.
    # The forms of the reset time in the message text ("resets 2am (Europe/Berlin)", "resets Nov 30 at 9am"), which
    # the message shapes in tests/fixtures/harness/claude_usage_messages.txt carry. A zone is a parenthesised name
    # with a slash: other text in parentheses, such as (overloaded_error), is not one.
    _TIME = r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b"
    # A zone is Area/Location, or a one-word name that starts with a capital (UTC, GMT, EST); lower case with an
    # underscore, as in (overloaded_error), is not one.
    _ZONE = r"(?:\s*\(([A-Za-z_]+(?:/[A-Za-z0-9_+\-]+)+|(?-i:[A-Z][A-Za-z0-9+\-]*))\))?"
    _MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    _RESET_DAY = re.compile(rf"resets\s+({'|'.join(_MONTHS)})\s+(\d{{1,2}}),?\s+(?:at\s+)?{_TIME}{_ZONE}", re.I)
    _RESET_TIME = re.compile(rf"resets\s+{_TIME}{_ZONE}", re.I)
    # The reset forms only read a time from a message that is already a limit; they never make one.
    usage_patterns = COMMON_USAGE_PATTERNS

    @classmethod
    def reset_time(cls, text, now, rate_event, overload_retry):
        """The reset time from the latest rate_limit_info, else each "resets ..." form in the message text in turn,
        else (overloaded service only) the retry delay. One that cannot be used (a stale event, "resets 13pm", a time
        more than USAGE_RESET_MAX ahead) gives way to the next, since usage_limit would only throw it away."""
        def candidates():
            yield cls._event_reset(rate_event)
            for rx, dated in ((cls._RESET_DAY, True), (cls._RESET_TIME, False)):
                for m in rx.finditer(text):
                    yield cls._text_reset(m, dated, now)
            if "overloaded_error" in text.lower():  # matched without regard to case, as the usage patterns are
                yield now + overload_retry
        return next((at for at in candidates() if at is not None and now < at <= now + USAGE_RESET_MAX), None)

    @staticmethod
    def _event_reset(info):
        """The latest resetsAt among the windows (and the top level) whose status is not "allowed", or None."""
        if not isinstance(info, dict):
            return None
        windows = info.get("unifiedWindows")
        parts = [info] + [w for w in windows.values() if isinstance(w, dict)] if isinstance(windows, dict) else [info]
        # A rejected window is the one that stops the run; allowed_warning only says a window is nearly used, so it
        # is no limit (its far-off reset would replace the delay of an overload or of a five-hour rejection).
        stopped = [p for p in parts if p.get("status") == "rejected"] or \
            [p for p in parts if "status" in p and p["status"] not in ("allowed", "allowed_warning")]
        times = [p["resetsAt"] for p in stopped
                 if isinstance(p.get("resetsAt"), (int, float)) and not isinstance(p.get("resetsAt"), bool)]
        return float(max(times)) if times else None

    @classmethod
    def _text_reset(cls, m, dated, now):
        """The epoch seconds a matched "resets ..." form names, or None when the zone or date cannot be read."""
        *day, hour, minute, ampm, zone = m.groups()
        hour, minute = int(hour), int(minute or 0)
        if not 1 <= hour <= 12 or minute > 59:
            return None
        hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
        try:
            tz = None
            if zone:
                from zoneinfo import ZoneInfo
                tz = ZoneInfo(zone)
            here = datetime.fromtimestamp(now, tz)  # no zone: the machine's local time
            if dated:
                mon, d = cls._MONTHS.index(day[0].lower()) + 1, int(day[1])
                at = cls._ahead(here.replace(month=mon, day=d, hour=hour, minute=minute, second=0, microsecond=0),
                                now)
                if at.timestamp() <= now:
                    at = at.replace(year=at.year + 1)
            else:
                at = cls._ahead(here.replace(hour=hour, minute=minute, second=0, microsecond=0), now)
                if at.timestamp() <= now:
                    at += timedelta(days=1)
            return at.timestamp()
        except Exception:  # an unknown zone, or a date that does not exist (Feb 30)
            return None

    @staticmethod
    def _ahead(at, now):
        """at, or its second pass when the clocks go back and only that one is still ahead of now: replace() keeps
        the fold of now, so at 02:50 summer time "2:15am" would be the past 02:15 summer time, not the 02:15 winter
        time that comes 25 minutes later."""
        later = at.replace(fold=1)
        return later if at.timestamp() <= now < later.timestamp() else at

    NOISE_SUBTYPES = ("background_tasks_changed", "post_turn_summary", "api_retry")
    NOISE_PREFIXES = ("task_", "hook_")

    @classmethod
    def _is_noise(cls, data):
        if data.get("type") == "rate_limit_event":
            return True
        if data.get("type") == "tool_progress" and data.get("heartbeat"):
            return True
        sub = _as_text(data.get("subtype"))
        return data.get("type") == "system" and (sub in cls.NOISE_SUBTYPES or sub.startswith(cls.NOISE_PREFIXES))

    def read_sandbox(self):
        rc, out = self.run("--help")
        return rc == 0 and all(f in out for f in ("--permission-mode", "--allowedTools", "--strict-mcp-config"))

    # authMethod values of `claude auth status` that are a key, not an account sign-in.
    KEY_AUTH_METHODS = ("api_key", "api_key_helper")

    def auth_evidence(self):
        """`claude auth status` prints JSON (live 2026-11-26, 2.1.332, a subscription sign-in: loggedIn true,
        authMethod "claude.ai", apiProvider "firstParty"). An apiProvider other than firstParty is a cloud provider;
        a key authMethod is an API key; any other signed-in method counts as OAuth. A CLI without the command, or
        signed out, is judged by the environment variables that select a provider or carry a key."""
        raw = self.run(*self.auth_cmd)[1]
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("loggedIn"):
            method, provider = _as_text(data.get("authMethod")), _as_text(data.get("apiProvider"))
            said = f"claude auth status: authMethod {method or '?'}, apiProvider {provider or '?'}"
            if provider not in ("", "firstParty") or method == "third_party":
                return "cloud", said
            return ("api-key" if method in self.KEY_AUTH_METHODS else "oauth"), said
        for k in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
            if _on(self.env.get(k)):
                return "cloud", f"{k} is set"
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            if str(self.env.get(k) or "").strip():
                return "api-key", f"{k} is set"
        return "oauth", "assumed: claude auth status reported no sign-in, and no key or provider variable is set"

    @classmethod
    def permission_args(cls, access, write_dirs=(), git_dirs=(), workdir=None, mcp=False):
        """Read-only: `git -C` is allowed only on the git_dirs, in the spellings _shell_spellings gives (a path it
        cannot spell safely is left out: `git -C` on it is denied). A write dir that cannot be named safely in a rule
        is refused (ValueError) rather than left out, since the worker could not write its output."""
        if access == "read":
            # "//" marks an absolute path in a permission rule; Edit rules cover every file-editing tool.
            bad = [str(d) for d in write_dirs if _RULE_UNSAFE.search(str(Path(d).resolve()))]
            if bad:
                raise ValueError(f"output folder {bad[0]!r} has a character a permission rule cannot hold "
                                 "(one of ( ) * ? [ ] \\ or a control character); use a folder without it")
            writes = [f"{tool}(/{Path(d).resolve()}/**)" for d in write_dirs for tool in ("Edit", "Write")]
            paths = dict.fromkeys(s for d in git_dirs for p in _git_dir_spellings(d, workdir)
                                  for s in _shell_spellings(p))
            dash_c = [f"Bash(git -C {p} {c} *)" for p in paths for c in READ_ONLY_GIT]
            # One comma-joined value: --allowedTools is variadic and must not swallow later arguments.
            # --strict-mcp-config with no --mcp-config: no MCP servers (none of them is read-only by contract).
            return ["--permission-mode", "dontAsk", "--allowedTools", ",".join(cls.READ_ONLY_TOOLS + dash_c + writes),
                    "--disallowedTools", ",".join(cls.READ_ONLY_DENY), "--strict-mcp-config"]
        # Crew need no MCP server (only the flight director's JIRA jobs do): --strict-mcp-config starts none.
        return ["--dangerously-skip-permissions"] + ([] if mcp else ["--strict-mcp-config"])

    _broken = None

    def broken_reason(self):
        return self._broken

    def models(self):
        self._broken = None
        rc, raw = self.run(*self.models_cmd)
        if rc != 0 or "--model" not in raw:
            return []
        efforts = ["default"]
        m_flag = re.search(r"(?m)^\s*--effort\b[^\n]*(?:\n(?!\s*-)[^\n]*)*", raw)
        if m_flag:
            block = m_flag.group(0)
            parsed = []
            for grp in re.findall(r"\(([^)]+)\)", block):
                items = [x.strip(" \"'") for x in grp.split(",")]
                cand = [x for x in items if x in EFFORTS]
                if cand:
                    parsed = cand
                    break
            if not parsed:
                # A CLI that has the flag but lists no known levels is one this adapter cannot read: say so, rather
                # than guess levels the CLI may reject. A CLI with no --effort flag at all is the known case below.
                self._broken = "could not read the effort levels from claude --help"
                return []
            efforts = parsed
        models = [
            {"model": "opus", "label": "Claude Opus", "efforts": list(efforts)},
            {"model": "sonnet", "label": "Claude Sonnet", "efforts": list(efforts)},
            {"model": "haiku", "label": "Claude Haiku", "efforts": ["default"]},
        ]
        # --help names the current aliases ("e.g. 'fable', 'opus', or 'sonnet'"); add any new one after the base three
        # (catalog order is only menu order). A quoted name with a digit or dash is a full model id, not an alias.
        m_model = re.search(r"(?m)^\s*--model\b[^\n]*(?:\n(?!\s*-)[^\n]*)*", raw)
        for alias in re.findall(r"'([a-z]+)'", m_model.group(0) if m_model else ""):
            if all(m["model"] != alias for m in models):
                models.append({"model": alias, "label": f"Claude {alias.capitalize()}", "efforts": list(efforts)})
        return models

    def _parse_plugins(self):
        rc, raw = self.run("plugin", "list")
        if rc != 0:
            return [], [], {}
        ids, paths, versions = [], [], {}
        for block in re.split(r"(?m)^\s*❯\s+", raw)[1:]:
            lines = block.splitlines()
            pid = lines[0].strip() if lines else ""
            if not pid:
                continue
            status = ""
            path = ""
            version = ""
            for line in lines[1:]:
                s = line.strip()
                if s.startswith("Status:"):
                    status = s.partition(":")[2].strip().lower()
                elif s.startswith("Path:"):
                    path = s.partition(":")[2].strip()
                elif s.startswith("Version:"):
                    version = s.partition(":")[2].strip()
            if (
                re.search(r"\b(enabled|loaded)\b", status)
                and not re.search(r"\b(disabled|unloaded|not\s+(?:enabled|loaded))\b", status)
            ):
                if pid not in ids:
                    ids.append(pid)
                if path and path not in paths:
                    paths.append(path)
                if version and version not in versions.setdefault(pid, []):
                    versions[pid].append(version)
        return ids, paths, versions

    def plugins(self):
        return self._parse_plugins()[0]

    def _plugin_paths(self):
        return self._parse_plugins()[1]

    def mcp(self):
        rc, raw = self.run("mcp", "list")
        if rc != 0:
            return {}
        out = {}
        for line in raw.splitlines():
            # The name runs to the first colon followed by whitespace (plugin servers: plugin:<plugin>:<name>).
            m = re.match(r"^([^\n]+?):\s+\S+.*\s+-\s+(.+)$", line.strip())
            if m:
                status = m.group(2).lower()
                out[m.group(1).strip()] = (
                    bool(re.search(r"\bconnected\b", status))
                    and not re.search(r"\b(?:dis|not\s+)connected\b", status)
                )
        return out

    def user_skill_dirs(self):
        return [self.home / ".claude" / "skills"]

    def skill_roots(self):
        roots = list(self.user_skill_dirs())
        cache_root = self.home / ".claude" / "plugins" / "cache"
        ids, _, versions = self._parse_plugins()
        for pid in ids:
            if "@" not in pid:
                continue
            plugin, _, marketplace = pid.partition("@")
            plugin_cache = cache_root / marketplace / plugin
            if plugin_cache.is_dir():
                # Only the installed version: the cache keeps older ones, whose removed skills must not count.
                installed = [plugin_cache / v / "skills" for v in versions.get(pid, [])]
                installed = [d for d in installed if d.is_dir()]
                newest = sorted(
                    (d for d in plugin_cache.glob("*/skills") if d.is_dir()),
                    key=lambda p: (tuple(int(x) for x in re.findall(r"\d+", p.parent.name)), p.parent.name),
                    reverse=True,
                )[:1]
                roots.extend(installed or newest)
        for p in self._plugin_paths():
            sdir = Path(p) / "skills"
            if sdir.is_dir():
                roots.append(sdir)
        bundled = Path(__file__).resolve().parent.parent / "skills"
        if not getattr(self.runner, "fixtures", False) and bundled.is_dir():
            roots.append(bundled)
        return roots

    @classmethod
    def is_envelope(cls, data):
        return (
            isinstance(data, dict)
            and data.get("type") == "result"
            and bool({"session_id", "result", "is_error"} & data.keys())
        )

    @classmethod
    def extract_envelope(cls, data, returncode, exe, conversation_id=None, raw_err=""):
        returned_id = _as_text(data.get("session_id")).strip()
        conv_id = returned_id or conversation_id or ""
        subtype = _as_text(data.get("subtype")).strip()
        is_error = bool(data.get("is_error"))
        resp = _as_text(data.get("result"))
        raw_errs = data.get("errors")
        errs = "; ".join(_as_text(x) for x in raw_errs if x is not None) if isinstance(raw_errs, list) else _as_text(raw_errs)
        ok = (returncode == 0 and not is_error and (not subtype or subtype == "success"))
        detail = (
            ""
            if ok
            else (errs or _as_text(data.get("error")) or resp or raw_err or f"{exe} exited {returncode} (subtype={subtype or 'unknown'})").strip()
        )
        return {
            "ok": ok,
            "returned_id": returned_id,
            "conv_id": conv_id,
            "response": resp,
            "detail": detail,
        }

    @classmethod
    def parse_stream_event(cls, data, acc=None):
        """Also records in acc, for exec_prompt: "turn" (and "active") when the event belongs to a turn (system/init,
        assistant, user), and "background", the number of background commands (run_in_background Bash) the latest
        background_tasks_changed listed. Claude Code prints a result when the model ends its turn even while one
        runs, stays alive, and starts a new turn (system/init) with a second result when it ends (live 2026-11-24).
        Task events (task_started, task_updated, task_notification, ...) are not turn activity: they only come with
        the background count. Nor are hook_*, task_summary, post_turn_summary and rate_limit_event, which also come
        after a result."""
        if not isinstance(data, dict):
            return None, None
        if cls.is_envelope(data):
            return None, data
        acc = {} if acc is None else acc
        ev_type = data.get("type")
        if ev_type in ("assistant", "user") or (ev_type == "system" and data.get("subtype") == "init"):
            acc["turn"] = True
        if ev_type and not cls._is_noise(data):
            acc["active"] = True
        if ev_type == "rate_limit_event" and isinstance(data.get("rate_limit_info"), dict):
            acc["rate_event"] = data["rate_limit_info"]  # the latest one, for the reset time of a limit
        if ev_type == "system" and data.get("subtype") == "background_tasks_changed":
            acc["background"] = len(data["tasks"]) if isinstance(data.get("tasks"), list) else 0
        if ev_type == "system" and data.get("subtype") == "init":
            sid = _as_text(data.get("session_id")).strip()
            if sid:
                acc["conversation_id"] = sid  # for exec_prompt: resume a worker stopped before its result
            return (f"init session={sid}" if sid else "init"), None
        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
        content = msg.get("content") if isinstance(msg.get("content"), list) else []
        blocks = [b for b in content if isinstance(b, dict)]
        if ev_type == "assistant":
            parts = []
            texts = [_as_text(b.get("text")) for b in blocks if b.get("type") == "text"]
            said = _one_line(" ".join(texts), 160)
            if said:
                parts.append(f"says: {said}")
            for block in blocks:
                if block.get("type") != "tool_use":
                    continue
                name = _as_text(block.get("name")).strip() or "tool"
                if name == "TodoWrite":
                    parts.append(_todo_summary(block.get("input")))
                    continue
                hint = _summarize_tool_args(block.get("input"))
                parts.append(f"tool: {name} ({hint})" if hint else f"tool: {name}")
            return (" | ".join(p for p in parts if p) or None), None
        if ev_type == "user":
            errors = [_one_line(_block_text(b.get("content")), 160) for b in blocks
                      if b.get("type") == "tool_result" and b.get("is_error")]
            if errors:
                return f"tool error: {errors[0]}", None
        return None, None
