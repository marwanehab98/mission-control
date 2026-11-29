"""Run the run's check commands in a worktree, log every result, then put the worktree
back exactly at <head>, so build or test output never voids a later review.

Usage:
  python3 -I gate.py --flight-manifest <DOCS_DIR>/flight-manifest.txt --worktree <path> --head <sha>
      --log <file> [--prefix GATE|VERIFY] [--skip "<name> <name>..."] [--repo <key>]

--prefix GATE (the default) runs GATE_1, GATE_2, ... and falls back to VERIFY_1, ...
when flight-manifest has no GATE_ lines. --prefix VERIFY runs only VERIFY_ lines.
--log may contain {n}: it becomes the first number with no existing file, so a rerun never
overwrites an earlier log. --skip names checks (e.g. "VERIFY_1 VERIFY_2", from flight-manifest'
BASELINE_SKIP) that are logged as skipped and not run, when they are among the chosen checks;
a name no GATE_ or VERIFY_ line has is bad usage, so one --skip serves both baseline runs.
--repo <key> (multi-repo) runs that repo's GATE_<key>_n / VERIFY_<key>_n lines instead.
Each command runs with the shell, from the worktree root. All commands run even after
one fails, so the log shows every failure at once.
Exit 0: every command passed and the worktree is clean at <head>.
Exit 1: a command failed (the log has its output); the worktree is clean at <head>.
Exit 2: the worktree was not clean at <head> before the checks (HEAD_MOVED, TREE_DIRTY), could not be restored
to <head> after them (NOT_RESTORED), or git itself failed so its state is unknown (STATUS_FAILED <git's message>,
RESTORE_FAILED <git's message>); prints why.  Exit 64: bad usage.
Exit 128+n: stopped by signal n (TERM, INT, HUP); the running check is killed and the worktree is still put back.
"""
import argparse
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

LINE = re.compile(r"(GATE|VERIFY)_(\d+)=(.*)")
DEFAULT_GATE_TIMEOUT = 1800


def _timeout():
    raw = os.environ.get("GATE_TIMEOUT")
    if raw is None or raw.strip() == "":
        return DEFAULT_GATE_TIMEOUT
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_GATE_TIMEOUT
    return None if val <= 0 else val


def _line_re(repo=None):
    if repo:
        return re.compile(rf"(GATE|VERIFY)_{re.escape(repo)}_(\d+)=(.*)")
    return LINE


def commands(flight_manifest, prefix, repo=None):
    pat = _line_re(repo)
    found = {"GATE": [], "VERIFY": []}
    for line in Path(flight_manifest).read_text(encoding="utf-8").splitlines():
        m = pat.fullmatch(line.strip())
        if m and m.group(3).strip():
            name = f"{m.group(1)}_{repo}_{m.group(2)}" if repo else f"{m.group(1)}_{m.group(2)}"
            found[m.group(1)].append((int(m.group(2)), name, m.group(3).strip()))
    chosen = found["GATE"] if prefix == "GATE" and found["GATE"] else found["VERIFY"]
    return sorted(chosen)


def commands_all(flight_manifest, prefix, repo=None):
    """Every check with this prefix, with no fallback (for validating --skip names)."""
    tag = f"{prefix}_{repo}_" if repo else f"{prefix}_"
    return [c for c in commands(flight_manifest, prefix, repo=repo) if c[1].startswith(tag)]


def git(wt, *args):
    return subprocess.run(["git", "-C", wt, *args], capture_output=True, text=True, errors="replace")


def status(wt):
    """`git status --porcelain` of the worktree, or None when git status fails (printed as STATUS_FAILED):
    a failed status must never read as a clean tree."""
    r = git(wt, "status", "--porcelain", "--untracked-files=all")
    if r.returncode != 0:
        print(f"STATUS_FAILED {' '.join(r.stderr.split())}")
        return None
    return r.stdout.strip()


_ACTIVE = []


def _kill_group(pid, sig=signal.SIGKILL):
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class Stopped(Exception):
    """A stop signal arrived (a pause sends TERM). It unwinds main's check loop so the worktree is still put back."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _on_signal(signum, _frame):
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # a second signal must not cut the restore short
        signal.signal(sig, signal.SIG_IGN)
    for pid in list(_ACTIVE):
        _kill_group(pid)
    raise Stopped(signum)


def _run_cmd(cmd, cwd, timeout):
    """Run one check with the shell. Output goes to temp files, not pipes, and the wait is on the process
    itself, so a background child that keeps the output open (`npm run dev &`) cannot turn a pass into a
    timeout. Whatever the command started is killed when it ends. Returns (rc or None on timeout, out, err)."""
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out_f, \
            tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err_f:
        proc = subprocess.Popen(cmd, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out_f, stderr=err_f,
                                start_new_session=True)
        _ACTIVE.append(proc.pid)
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            rc = None
        finally:
            _kill_group(proc.pid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            _ACTIVE.remove(proc.pid)
        out_f.seek(0)
        err_f.seek(0)
        return rc, out_f.read(), err_f.read()


def _restore(wt, want):
    """Put the worktree back exactly at want. None when it is; 2, with why printed, when it is not or git failed."""
    # Build and test output that is not gitignored would look like a reviewer's edit later.
    for step in (("reset", "--hard", want), ("clean", "-ffd")):
        r = git(wt, *step)
        if r.returncode != 0:
            print(f"RESTORE_FAILED git {' '.join(step)}: {' '.join(r.stderr.split())}")
            return 2
    dirty = status(wt)
    if dirty is None:
        return 2
    if dirty or git(wt, "rev-parse", "HEAD").stdout.strip() != want:
        print(f"NOT_RESTORED\n{dirty}")
        return 2
    return None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--flight-manifest", required=True)
    p.add_argument("--worktree", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--prefix", choices=["GATE", "VERIFY"], default="GATE")
    p.add_argument("--skip", default="")
    p.add_argument("--repo", default="")
    a = p.parse_args()
    repo = a.repo.strip() or None
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _on_signal)

    cmds = commands(a.flight_manifest, a.prefix, repo=repo)
    if not cmds:
        tag = f"{a.prefix}_{repo}_n or VERIFY_{repo}_n" if repo else f"{a.prefix}_n or VERIFY_n"
        print(f"NO_COMMANDS no {tag} lines in {a.flight_manifest}")
        return 64
    skip = a.skip.split()
    every = [name for prefix in ("GATE", "VERIFY") for _, name, _ in commands_all(a.flight_manifest, prefix, repo=repo)]
    unknown = [s for s in skip if s not in every]
    if unknown:
        print(f"UNKNOWN_SKIP {' '.join(unknown)} (checks: {' '.join(every)})")
        return 64
    head = git(a.worktree, "rev-parse", "HEAD").stdout.strip()
    want = git(a.worktree, "rev-parse", f"{a.head}^{{commit}}").stdout.strip()
    if not want or head != want:
        print(f"HEAD_MOVED expected={a.head} actual={head}")
        return 2
    pre_dirty = status(a.worktree)
    if pre_dirty is None:
        return 2
    if pre_dirty:
        print(f"TREE_DIRTY\n{pre_dirty}")
        return 2

    log = Path(a.log)
    log.parent.mkdir(parents=True, exist_ok=True)
    if "{n}" in log.name:
        n = 1
        while (log.parent / log.name.format(n=n)).exists():
            n += 1
        log = log.parent / log.name.format(n=n)
    timeout = _timeout()
    failed = []
    try:
        with log.open("w", encoding="utf-8") as f:
            f.write(f"worktree={a.worktree} head={want}\n")
            for _, name, cmd in cmds:
                if name in skip:
                    f.write(f"\n=== {name} skipped (BASELINE_SKIP): {cmd}\n")
                    print(f"{name} skipped")
                    continue
                rc, out_s, err_s = _run_cmd(cmd, a.worktree, timeout)
                if rc is None:
                    f.write(f"\n=== {name}: {cmd}\n{out_s}{err_s}\n=== {name} timed out after {timeout}s\n")
                    print(f"{name} timed out")
                    failed.append(name)
                else:
                    f.write(f"\n=== {name}: {cmd}\n{out_s}{err_s}\n=== {name} exit={rc}\n")
                    print(f"{name} exit={rc}")
                    if rc != 0:
                        failed.append(name)
    except Stopped as e:
        # What the stopped check wrote would otherwise be left for the next start: TREE_DIRTY for the next gate, a
        # worker's uncommitted work for the next check-tree.sh.
        _restore(a.worktree, want)
        print(f"STOPPED by signal {e.signum}")
        return 128 + e.signum

    rc = _restore(a.worktree, want)
    if rc is not None:
        return rc
    if failed:
        print(f"FAILED {' '.join(failed)} log={log}")
        return 1
    print(f"PASSED log={log}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stopped as e:  # before the checks started or after the worktree was put back: nothing to restore
        sys.exit(128 + e.signum)
