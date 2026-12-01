"""Adapter for Antigravity (the `agy` CLI): the commands it is asked, its permission flags and its stream format.
A module is not run; harnesses.py registers the class in ADAPTERS.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script dir from sys.path
from pairs import EFFORTS  # noqa: E402,F401
from harness_base import COMMON_USAGE_PATTERNS  # noqa: E402
from harness_base import (Adapter, READ_ONLY_GIT, _RULE_UNSAFE, _as_text, _block_text, _git_dir_spellings,  # noqa: E402,F401
                          _on, _one_line, _shell_spellings, _summarize_tool_args, _todo_summary)


class AntigravityAdapter(Adapter):
    name, binary = "antigravity", "agy"
    # The forms of the delay in the message text: "reset(s) after 2h30m5s", "retry in 34.07s" and a
    # `"retryDelay": "12s"` field, as in Google's published error shapes (not seen from a limit hit live).
    _SEC = r"\d+(?:\.\d+)?"
    _AFTER = re.compile(r"resets?\s+after\s+(?:(\d+)\s*h(?![a-z])\s*)?(?:(\d+)\s*m(?![a-z])\s*)?"
                        rf"(?:({_SEC})\s*s(?![a-z]))?", re.I)
    _RETRY = re.compile(rf"retry\s+in\s+({_SEC})s\b|\"retryDelay\"\s*:\s*\"({_SEC})s\"", re.I)
    usage_patterns = COMMON_USAGE_PATTERNS  # the delay forms only read a time from a message that is a limit

    @classmethod
    def reset_time(cls, text, now, rate_event, overload_retry):
        """The reset time from the delay in the message text, else (overloaded service only) the retry delay. A
        "reset after" with no delay in it ("connection reset after error") is passed over for a later one."""
        m = next((m for m in cls._AFTER.finditer(text) if any(m.groups())), None)
        if m:
            h, mi, sec = m.groups()
            return now + int(h or 0) * 3600 + int(mi or 0) * 60 + float(sec or 0)
        m = cls._RETRY.search(text)
        if m:
            return now + float(m.group(1) or m.group(2))
        # Matched without regard to case, as the usage patterns are.
        return now + overload_retry if "overloaded_error" in text.lower() else None
    # A command run in an agy session is a descendant of the agy process (live 2026-11-26, 1.5.18, an interactive
    # session; a -p worker's too: common.py stops them through it). No variable is known to be set by agy for its
    # commands: other ANTIGRAVITY_* and AGY_* names are settings a user exports. The Antigravity IDE's agent runs its
    # commands under antigravity -> language_server -> bash, with no agy among them, and sets these two for them
    # (seen live in an Antigravity session, 2026-11-29); "antigravity" is no session process, since a plain IDE
    # terminal runs under it too.
    session_procs = ("agy",)
    session_env = ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID")
    # Antigravity Additional Terms §6 (read 2026-12-01): running the unmodified harness through supported interfaces
    # is permitted, among them the CLI in headless mode and calling it as a tool or subagent from another harness.
    cross_harness_oauth = True
    terms_url = "https://antigravity.google/terms/"
    terms_note = ("Antigravity terms (section 6) allow the unmodified agy CLI to run headless as a tool or subagent "
                  "of another harness")
    env_keep = (r"^GEMINI_", r"^ANTIGRAVITY_", r"^AGY_", r"^GOOGLE_CLOUD_PROJECT$", r"^GOOGLE_API_KEY$", r"^GOOGLE_GENAI_")
    provider_env = (("AGY_ADC_AUTH", r"^(GOOGLE_|GCLOUD_|CLOUDSDK_)"),)
    cumulative_usage = True  # live run 2026-11-23: a resumed turn reported turns=2 and the first turn's tokens too
    styles = ["slug", "flag"]
    models_cmd = ("models",)
    exe_state_key = "AGY"
    resume_flag = "--conversation"

    def read_sandbox(self):
        rc, out = self.run("--help")
        return rc == 0 and all(f in out for f in ("--sandbox", "--settings"))

    # Where agy keeps the saved Google sign-in (cli-facts.md): the OS keyring under this service and account, or,
    # where it cannot use one, this file under ~/.gemini/antigravity-cli. Only their presence is looked at.
    KEYRING = ("gemini", "antigravity")
    TOKEN_FILE = "antigravity-oauth-token"

    def user_settings(self):
        """userSettings of ~/.gemini/config/config.json ({} when the file is missing or unreadable)."""
        try:
            data = json.loads((self.home / ".gemini" / "config" / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        settings = data.get("userSettings") if isinstance(data, dict) else None
        return settings if isinstance(settings, dict) else {}

    def model_provider(self):
        """modelProvider in ~/.gemini/antigravity-cli/settings.json ("" when unset or the file is unreadable)."""
        try:
            data = json.loads((self.home / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        return _as_text(data.get("modelProvider")).strip() if isinstance(data, dict) else ""

    def saved_sign_in(self):
        """Where a saved Google sign-in is found, or "": its token file, or its keyring entry. The keyring is
        asked only whether the entry exists (Secret Service SearchItems returns item paths; macOS `security`
        without -g or -w prints attributes): the token is never read. A command the system lacks finds nothing."""
        if (self.home / ".gemini" / "antigravity-cli" / self.TOKEN_FILE).is_file():
            return f"token file ~/.gemini/antigravity-cli/{self.TOKEN_FILE}"
        service, account = self.KEYRING
        rc, out = self.runner(["gdbus", "call", "--session", "--dest", "org.freedesktop.secrets", "--object-path",
                               "/org/freedesktop/secrets", "--method", "org.freedesktop.Secret.Service.SearchItems",
                               f"{{'service': '{service}', 'username': '{account}'}}"])
        if rc == 0 and "/org/freedesktop/secrets/" in out:
            return f"keyring entry {account} on {service}"
        rc, _ = self.runner(["security", "find-generic-password", "-s", service, "-a", account])
        return f"Keychain entry {account} on {service}" if rc == 0 else ""

    def auth_evidence(self):
        """agy has no command that reports its sign-in (1.5.18), so each way to connect is looked for where agy
        itself reads it (cli-facts.md): Application Default Credentials (AGY_ADC_AUTH, or enableAdc in its user
        settings); the Gemini API, which agy uses only with modelProvider "gemini" in its settings.json, and then
        requires GEMINI_API_KEY (without the key it refuses to run: it never falls back to the sign-in); else the
        saved Google sign-in. GEMINI_API_KEY without that setting changes nothing: agy stays on the sign-in
        (live 2026-11-26). GOOGLE_APPLICATION_CREDENTIALS alone is not a way to connect either."""
        if _on(self.env.get("AGY_ADC_AUTH")):
            return "cloud", "AGY_ADC_AUTH is set (Application Default Credentials)"
        if self.user_settings().get("enableAdc") is True:
            return "cloud", "enableAdc is on in ~/.gemini/config/config.json (Application Default Credentials)"
        provider = self.model_provider()
        if provider == "gemini":
            return "api-key", 'modelProvider is "gemini" in ~/.gemini/antigravity-cli/settings.json (Gemini API key)'
        ignored = ("; GEMINI_API_KEY is set, but agy uses it only with modelProvider \"gemini\" in its settings.json"
                   if str(self.env.get("GEMINI_API_KEY") or "").strip() else "")
        if provider:
            return "oauth", f"assumed: modelProvider {provider!r} in agy's settings.json is not one this code knows"
        found = self.saved_sign_in()
        if found:
            return "oauth", f"saved Google sign-in: {found}{ignored}"
        return "oauth", f"assumed: no Gemini API or ADC setting, and no saved sign-in was found to confirm it{ignored}"

    @classmethod
    def permission_args(cls, access, write_dirs=(), git_dirs=(), workdir=None, mcp=False):
        """Read-only workers: the terminal sandbox instead of --dangerously-skip-permissions (which by design also
        approves sandbox bypasses, antigravity-cli#36). Commands run without prompts inside the sandbox: no
        network, no writes outside the workspace. File tools may write only in the workspace and write_dirs
        (allowNonWorkspaceAccess=false plus a write_file allow rule per dir); reading stays open, for skill files.
        Headless agy soft-denies anything else, which ends the worker's run. Verified live 2026-11-23 with targets
        under $HOME (/tmp stays writable in the sandbox).
        No --add-dir for write_dirs: when the added folder lies in a worktree of the same repository (RUN_DIR in the
        docs worktree), the shell starts there instead of in the worker's worktree. Without it the shell starts in
        the worker's own folder, and both the file tool and the shell can still write the output folder (the
        write_file rule covers both; verified live 2026-11-24).
        agy has no flag that keeps MCP servers from starting; a session-only deny rule (`mcp(*)`, which the
        changelog says holds even under --dangerously-skip-permissions) refuses every MCP tool call instead.
        Verified live 2026-11-24 with the crew profile: the call was refused ("Permission denied for
        mcp(atlassian-mcp-server/atlassianUserInfo)")."""
        if access != "read":
            no_mcp = {"permissions": {"deny": ["mcp(*)"]}}
            return ["--dangerously-skip-permissions"] + ([] if mcp else
                                                          ["--settings", json.dumps(no_mcp, separators=(",", ":"))])
        dirs = [str(Path(d).resolve()) for d in write_dirs]
        bad = [d for d in dirs if _RULE_UNSAFE.search(d)]
        if bad:
            raise ValueError(f"output folder {bad[0]!r} has a character a permission rule cannot hold "
                             "(one of ( ) * ? [ ] \\ or a control character); use a folder without it")
        settings = {
            "toolPermission": "proceed-in-sandbox",
            "enableTerminalSandbox": True,
            "allowNonWorkspaceAccess": False,
            "permissions": {
                "allow": ["read_file(*)", *[f"write_file({d})" for d in dirs]],
                "deny": ["read_url(*)", "execute_url(*)", "mcp(*)"],
            },
        }
        return ["--sandbox", "--settings", json.dumps(settings, separators=(",", ":"))]

    def models(self):
        rc, raw = self.run(*self.models_cmd)
        if rc != 0:
            return []
        by_model = {}
        for line in raw.splitlines():
            slug, _, label = line.partition("\t")
            slug = slug.strip()
            if not re.fullmatch(r"[A-Za-z0-9][\w.\-]*", slug):
                continue
            base, _, suffix = slug.rpartition("-")
            if base and suffix in EFFORTS:
                entry = by_model.setdefault(base, {"model": base, "label": re.sub(r"\s*\([^)]*\)$", "", label.strip()), "efforts": []})
                entry["efforts"].append(suffix)
            else:
                by_model.setdefault(slug, {"model": slug, "label": label.strip() or slug, "efforts": ["default"]})
        for e in by_model.values():
            e["efforts"].sort(key=lambda x: EFFORTS.index(x) if x in EFFORTS else -1)
        return list(by_model.values())

    def plugins(self):
        return re.findall(r"^- (\S+) \(enabled\b", self.run("plugin", "list")[1], re.M)

    def mcp(self):
        out = {}
        for line in self.run("mcp", "list")[1].splitlines():
            cols = line.split()
            if len(cols) >= 3 and cols[0] != "NAME" and cols[1] in ("stdio", "http", "sse"):
                out[cols[0]] = cols[2] == "enabled"
        return out

    def user_skill_dirs(self):
        return [self.home / ".gemini" / "config" / "skills"]

    def skill_roots(self):
        base = self.home / ".gemini" / "config"
        cli_dirs = [self.home / ".gemini" / "antigravity-cli" / "skills", self.home / ".gemini" / "skills"]
        plugin_dirs = [
            d
            for p in self.plugins()
            for d in (base / "plugins" / p / "skills", self.home / ".gemini" / "antigravity-cli" / "plugins" / p / "skills")
        ]
        roots = cli_dirs + self.user_skill_dirs() + plugin_dirs
        bundled = Path(__file__).resolve().parent.parent / "skills"
        if not getattr(self.runner, "fixtures", False) and bundled.is_dir():
            roots.append(bundled)
        return roots

    @classmethod
    def is_envelope(cls, data):
        return (
            isinstance(data, dict)
            and isinstance(data.get("status"), str)
            and bool({"response", "error", "conversation_id"} & data.keys())
        )

    @classmethod
    def extract_envelope(cls, data, returncode, exe, conversation_id=None, raw_err=""):
        returned_id = _as_text(data.get("conversation_id")).strip()
        conv_id = returned_id or conversation_id or ""
        status = _as_text(data.get("status")).strip()
        resp = _as_text(data.get("response"))
        err = _as_text(data.get("error"))
        ok = (status == "SUCCESS" and returncode == 0)
        denied = data.get("denied_actions") if isinstance(data.get("denied_actions"), list) else []
        if ok and denied and not resp.strip():
            # Headless agy ends the run, with no response, at the first action it could not get approved.
            names = ", ".join(_as_text(d.get("action") if isinstance(d, dict) else d) for d in denied)
            ok, err = False, f"the worker stopped at an action its permissions deny ({names}); no response"
        detail = "" if ok else (err or resp or raw_err or f"{exe} exited {returncode} (status={status})").strip()
        return {
            "ok": ok,
            "returned_id": returned_id,
            "conv_id": conv_id,
            "response": resp,
            "detail": detail,
        }

    @classmethod
    def _final_message(cls, last_text, response):
        """The worker's final message when the result's response joins earlier messages to it, else None.

        agy's response is every non-empty agent message of the turn joined with "\n": narration written before a
        tool call, and a message written before a background command ended (live runs 2026-11-24, agy 1.5.15). So
        a marker line (ASK:, FAILED:, RESULT:) in the last message can sit behind earlier text. last_text is the
        text of the turn's last non-empty agent_response step; it is the final message only when the stripped
        response ends with it and has something in front of it that ends with a line break (agy's separator; a
        match that starts mid-line means the stream missed part of the message, and the response is kept whole)."""
        final = (last_text or "").strip()
        whole = response.strip()
        if not (final and whole.endswith(final)):
            return None
        before = whole[:-len(final)]
        if not before.strip() or not re.search(r"\n[ \t]*\Z", before):
            return None
        return final

    @classmethod
    def parse_stderr_line(cls, line, acc):
        """agy prints "root agent idle; waiting for N background task(s) to finish" when the worker ends its turn
        while a command it moved to the background still runs (cli-facts.md): no result and no steps come until
        that command ends, so the worker is waiting, not stuck."""
        if _AGY_WAITING_RE.search(line):
            acc["waiting"] = True

    @classmethod
    def parse_stream_event(cls, data, acc=None):
        """agy stream-json (captured 2026-11-23): step_update events; an agent_response streams its text as
        text_delta pieces until its DONE event; a tool step is ACTIVE (tool_info.parameters), then DONE or ERROR
        (tool_info.error.message). acc["last_text"] keeps the text of the turn's last non-empty agent_response; at
        the result event, acc["final_response"] is set to that message when the result's response joins earlier
        messages to it (see _final_message), and removed otherwise."""
        if not isinstance(data, dict):
            return None, None
        acc = {} if acc is None else acc
        ev = data.get("event")
        if not isinstance(ev, str):
            ev = ""
        if ev == "result" and isinstance(data.get("result"), dict):
            result = data["result"]
            final = cls._final_message(acc.pop("last_text", ""), _as_text(result.get("response")))
            if final is None:
                acc.pop("final_response", None)
            else:
                acc["final_response"] = final
            return None, result
        if cls.is_envelope(data):
            return None, data
        if ev:
            # Every agy event but the result shows the worker at work (a result counts anyway); an error object
            # (no "event") does not.
            acc["active"] = True
        nested = data.get(ev) if isinstance(data.get(ev), dict) else {}
        # The captured stream (tests/fixtures/harness/agy_stream.ndjson) names the conversation at the top level of
        # the init event and inside every step_update.
        cid = _as_text(data.get("conversation_id") or nested.get("conversation_id")).strip()
        if cid:
            acc.setdefault("conversation_id", cid)  # for exec_prompt: resume a worker stopped before its result
        if ev == "init":
            return (f"init conv={cid}" if cid else "init"), None
        if ev == "step_update":
            su = nested or data
            step_type = _as_text(su.get("step_type")).strip()
            if step_type == "system_message":
                # The step that wakes the agent when a background command ends (cli-facts.md). Only this ends
                # "waiting": stdout and stderr are read apart, so a step printed just before the waiting line may be
                # seen after it. A stale "waiting" only lengthens the silence limit to the wait limit.
                acc.pop("waiting", None)
            state = _as_text(su.get("state")).strip().upper()
            tool_name = _as_text(su.get("tool_name")).strip()
            info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            if step_type == "tool" and tool_name:
                if state == "ERROR":
                    err = info.get("error") if isinstance(info.get("error"), dict) else {}
                    msg = _one_line(err.get("message") or err.get("type") or "failed", 160)
                    return f"tool error: {tool_name}: {msg}", None
                if state == "DONE":
                    # The ACTIVE event already showed the call; only a slow one is worth a second line.
                    dur = su.get("duration_seconds")
                    slow = isinstance(dur, (int, float)) and dur >= 10
                    return (f"tool done: {tool_name} ({dur:.0f}s)" if slow else None), None
                hint = _summarize_tool_args(info.get("parameters", info))
                return (f"tool: {tool_name} ({hint})" if hint else f"tool: {tool_name}"), None
            if step_type == "agent_response":
                key = f"text-{su.get('step_index')}"
                acc[key] = acc.get(key, "") + _as_text(su.get("text_delta"))
                if state == "DONE":
                    text = acc.pop(key)
                    if text.strip():
                        acc["last_text"] = text
                    said = _one_line(text, 160)
                    return (f"says: {said}" if said else None), None
        return None, None


_AGY_WAITING_RE = re.compile(r"waiting for \d+ background task")
