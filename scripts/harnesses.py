"""Harness adapters for Antigravity (`agy` CLI) and Claude Code (`claude` CLI).

Usage:
  python3 -I harnesses.py detect --out <file> [--fixtures DIR --home DIR]
  python3 -I harnesses.py args (--state <state.json> | --catalog <file>) --pair <pair>   # CLI model/effort args
  python3 -I harnesses.py skill-dir --catalog <file> --harness H --skill NAME
  python3 -I harnesses.py top-effort --catalog <file> --harness H --model M
  python3 -I harnesses.py install-dirs [--fixtures DIR --home DIR]   # name<TAB>skills folder<TAB>found|missing
  python3 -I harnesses.py session     # SESSION <harness> (<why>), or exit 1: SESSION unknown (<why>)

`detect` runs harness CLI commands and writes a catalog:
  {"detected_at": iso, "harnesses": {name: {binary, version, styles, models,
   skills: {name: folder}, plugins: [enabled], mcp: {name: ok}, broken: null|str, read_sandbox: bool,
   auth: "oauth"|"api-key"|"cloud", auth_why: str, cross_harness_oauth: bool, terms: {url, note},
   skill_dirs: [folder], plugin_cmd: str, mcp_cmd: str}}}
skill_dirs, plugin_cmd and mcp_cmd say where a missing requirement belongs (roles.py check prints them).
auth is how the harness is signed in, and auth_why what showed it. cross_harness_oauth says whether the harness's
terms let another harness's session run it as a worker on an OAuth sign-in, and terms where they say so; roles.py
warns about a pick on an "oauth" harness that does not allow it from another harness's session.
A harness whose binary is missing is left out; one whose model list parses empty is
recorded with `broken` set to the start of the raw output.
`args --state` reads CATALOG and the LAUNCH_STYLE_ keys from a run's state file; `args --catalog` (before
any run exists) uses the harness's first launch style.
Exit 0 ok. Exit 1 not found (skill-dir, top-effort) or bad input. Exit 64 bad usage.
"""
import argparse
import concurrent.futures
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script dir from sys.path
from pairs import EFFORTS, parse_pair, pair_key  # noqa: E402
# Every name this module defined before the adapters moved out is re-exported, so `from harnesses import X` works.
from harness_base import (Adapter, READ_ONLY_GIT, _RULE_UNSAFE, _as_text, _block_text, _git_dir_spellings,  # noqa: E402,F401
                          _on, _one_line, _shell_spellings, _summarize_tool_args, _todo_summary)
from harness_antigravity import _AGY_WAITING_RE, AntigravityAdapter  # noqa: E402,F401
from harness_claude import ClaudeAdapter  # noqa: E402,F401


def real_runner(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)
    # Some CLIs print help to stderr and exit 0 (agy --help): use stderr when stdout is empty.
    return r.returncode, r.stdout + (r.stderr if r.returncode or not r.stdout.strip() else "")


FIXTURE_FILES = {
    ("agy", "models"): "agy_models.txt",
    ("agy", "plugin", "list"): "agy_plugin_list.txt",
    ("agy", "mcp", "list"): "agy_mcp_list.txt",
    ("agy", "--version"): "agy_version.txt",
    ("agy", "--help"): "agy_help.txt",
    ("claude", "--version"): "claude_version.txt",
    ("claude", "--help"): "claude_help.txt",
    ("claude", "plugin", "list"): "claude_plugin_list.txt",
    ("claude", "mcp", "list"): "claude_mcp_list.txt",
    ("claude", "auth", "status"): "claude_auth_status.json",
}


def fixture_runner(fixtures, overrides=None):
    """Map each command to a captured file; a missing file means command not found (rc 127)."""
    names = {**FIXTURE_FILES, **(overrides or {})}
    def run(cmd):
        name = names.get(tuple(cmd))
        path = Path(fixtures) / name if name else None
        if not path or not path.is_file():
            return 127, f"{cmd[0]}: command not found"
        return 0, path.read_text(encoding="utf-8")
    run.fixtures = True
    return run


ADAPTERS = {"antigravity": AntigravityAdapter, "claude": ClaudeAdapter}


def get_adapter(harness):
    return ADAPTERS[harness]


SESSION_OVERRIDE = "MISSION_CONTROL_SESSION_HARNESS"  # names the session's harness outright (tests, odd setups)


def _ancestor_names():
    """The executable names of this process's ancestors, nearest first (`ps` comm, without its folder). Empty where
    `ps` is missing or fails."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,comm="], capture_output=True, text=True,
                             errors="replace", timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    table = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), os.path.basename(parts[2].strip()))
    names, pid, seen = [], os.getpid(), set()
    while pid in table and pid not in seen:
        seen.add(pid)
        pid = table[pid][0]
        if pid in table:
            names.append(table[pid][1])
    return names


def session_evidence(env=None, ancestors=None):
    """(harness or None, why): the harness whose CLI runs the session this process was started from. Each adapter
    names what marks its sessions; nothing is guessed. In order:
    - SESSION_OVERRIDE in the environment, when it names a known harness;
    - the nearest ancestor process that is a harness CLI (Adapter.session_procs), so a CLI started from inside
      another harness's shell is still the one detected;
    - the variables a CLI sets for the commands it runs (Adapter.session_env), when exactly one harness's are set.
    None when none of these settles it: the caller asks for --session-harness."""
    env = os.environ if env is None else env
    named = str(env.get(SESSION_OVERRIDE) or "").strip()
    if named in ADAPTERS:
        return named, f"{SESSION_OVERRIDE}={named}"
    for proc in (_ancestor_names() if ancestors is None else ancestors):
        for name, cls in ADAPTERS.items():
            if proc in cls.session_procs:
                return name, f"ancestor process {proc}"
    marked = {name: [k for k in cls.session_env if env.get(k)] for name, cls in ADAPTERS.items()}
    marked = {name: keys for name, keys in marked.items() if keys}
    if len(marked) == 1:
        name, keys = next(iter(marked.items()))
        return name, f"environment {' '.join(keys)}"
    if marked:
        return None, "the environment marks more than one harness: " + ", ".join(sorted(marked))
    return None, "no harness CLI among the ancestor processes, and no harness's variables in the environment"


def detect_session_harness(env=None, ancestors=None):
    return session_evidence(env, ancestors)[0]


def _prefetch(adapters, runner):
    """Run every command detect will ask of the adapters at once (some CLIs take seconds per command), filling
    each adapter's run cache; detect then reads the same answers it would have got one by one. Only for adapters
    whose binary is on PATH (or fixtures)."""
    fixtures = getattr(runner, "fixtures", False)
    jobs = [(a, args) for a in adapters if fixtures or shutil.which(a.binary)
            for args in dict.fromkeys((tuple(a.version_cmd), tuple(a.models_cmd), ("--help",), ("plugin", "list"),
                                       ("mcp", "list"), *([tuple(a.auth_cmd)] if a.auth_cmd else [])))]
    if not jobs:
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = [(a, args, pool.submit(runner, [a.binary, *args])) for a, args in jobs]
        for a, args, fut in futures:
            a._cache[args] = fut.result()


def detect(runner, home, env=None):
    cat = {"detected_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "harnesses": {}}
    adapters = {name: cls(runner, home, env) for name, cls in ADAPTERS.items()}
    _prefetch(adapters.values(), runner)
    for name, a in adapters.items():
        found = a.find()
        if not found:
            continue
        models = a.models()
        auth, auth_why = a.auth_evidence()
        cat["harnesses"][name] = {
            "binary": found["binary"], "version": found["version"],
            "styles": list(a.styles), "models": models, "skills": a.skills(), "plugins": a.plugins(),
            "mcp": a.mcp(), "broken": a.broken_reason() or (None if models else (a.raw_models()[:400] or "no output")),
            "read_sandbox": a.read_sandbox(), "auth": auth, "auth_why": auth_why,
            "cross_harness_oauth": a.cross_harness_oauth is True, "terms": {"url": a.terms_url, "note": a.terms_note},
            "skill_dirs": [str(d) for d in a.user_skill_dirs()],
            "plugin_cmd": f"{a.binary} plugin list", "mcp_cmd": f"{a.binary} mcp list",
        }
    return cat


def _model(catalog, harness, model):
    for m in catalog["harnesses"][harness]["models"]:
        if m["model"] == model:
            return m
    raise KeyError(f"{harness}:{model} not in catalog")


def launch_args(catalog, pair, style):
    if pair.harness not in catalog["harnesses"]:
        raise KeyError(f"harness {pair.harness} not in catalog")
    default = pair.effort == "default"
    if style == "slug":
        return ["--model", pair.model if default else f"{pair.model}-{pair.effort}"]
    if style == "flag":
        return ["--model", pair.model] + ([] if default else ["--effort", pair.effort])
    raise ValueError(f"unknown launch style {style!r}")


def top_effort(catalog, harness, model):
    efforts = _model(catalog, harness, model)["efforts"]
    known = [e for e in EFFORTS if e in efforts]
    return known[-1] if known else "default"


def pick_style(catalog, state, pair):
    own = state.get(f"LAUNCH_STYLE_{pair_key(pair)}")
    if own:
        return own
    prefix = f"LAUNCH_STYLE_{pair_key(pair.harness + ':')}"
    for k, v in sorted(state.items()):
        if k.startswith(prefix):
            return v
    return catalog["harnesses"][pair.harness]["styles"][0]


def main(argv=None):
    ap = argparse.ArgumentParser(prog="harnesses.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("detect")
    d.add_argument("--out", required=True)
    d.add_argument("--fixtures")
    d.add_argument("--home")
    a = sub.add_parser("args")
    src = a.add_mutually_exclusive_group(required=True)
    src.add_argument("--state")
    src.add_argument("--catalog")
    a.add_argument("--pair", required=True)
    s = sub.add_parser("skill-dir")
    s.add_argument("--catalog", required=True)
    s.add_argument("--harness", required=True)
    s.add_argument("--skill", required=True)
    sub.add_parser("session")
    i = sub.add_parser("install-dirs")
    i.add_argument("--fixtures")
    i.add_argument("--home")
    t = sub.add_parser("top-effort")
    t.add_argument("--catalog", required=True)
    t.add_argument("--harness", required=True)
    t.add_argument("--model", required=True)
    try:
        ns = ap.parse_args(argv)
    except SystemExit as e:
        return 64 if e.code else 0
    try:
        if ns.cmd == "detect":
            home = ns.home or os.path.expanduser("~")
            runner = fixture_runner(ns.fixtures) if ns.fixtures else real_runner
            env = {} if ns.fixtures else None
            Path(ns.out).write_text(json.dumps(detect(runner, home, env), indent=1) + "\n", encoding="utf-8")
        elif ns.cmd == "args":
            state = json.loads(Path(ns.state).read_text(encoding="utf-8")) if ns.state else {}
            catalog = json.loads(Path(ns.catalog or state["CATALOG"]).read_text(encoding="utf-8"))
            pair = parse_pair(ns.pair)
            print(shlex.join(launch_args(catalog, pair, pick_style(catalog, state, pair))))
        elif ns.cmd == "install-dirs":
            home = ns.home or os.path.expanduser("~")
            runner = fixture_runner(ns.fixtures) if ns.fixtures else real_runner
            env = {} if ns.fixtures else None
            for name, cls in ADAPTERS.items():
                a = cls(runner, home, env)
                print(f"{name}\t{a.user_skill_dirs()[0]}\t{'found' if a.find() else 'missing'}")
        elif ns.cmd == "session":
            name, why = session_evidence()
            print(f"SESSION {name or 'unknown'} ({why})")
            return 0 if name else 1
        elif ns.cmd == "skill-dir":
            cat = json.loads(Path(ns.catalog).read_text(encoding="utf-8"))
            folder = cat["harnesses"][ns.harness]["skills"].get(ns.skill)
            if not folder:
                print(f"ERROR skill {ns.skill} not found for {ns.harness}")
                return 1
            print(folder)
        else:
            cat = json.loads(Path(ns.catalog).read_text(encoding="utf-8"))
            print(top_effort(cat, ns.harness, ns.model))
    except (KeyError, ValueError, OSError) as e:
        print(f"ERROR {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
