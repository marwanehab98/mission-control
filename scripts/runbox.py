"""The run folder's records and the settings. It decides nothing about a run: it only reads and writes records.

A library with no command line. Standard library only, and it imports none of the plugin's other modules: common.py
imports it, so the reverse would be a circular import. Every function that takes run_dir accepts a Path or a str.

Files in a run folder:
  outbox/NNNN.json  one item for the session, written by the driver, numbered upward from 0001, never rewritten
  inbox/NNNN.json   one request for the driver, written by a session command, numbered the same way
  driver.json       what the driver says about itself; whether one is alive is read from the flock on .driver.lock
  .listener         {"gen", "beat"}: the listening sessions' generation and the epoch time of the last beat;
                    changed only under a flock on .listener.lock
  .outbox.pos       the number of the last outbox item delivered to a session

Every record is written whole: to a temporary file first, which is then renamed (the driver) or hard-linked to a
free number (a session command, so two never share one) into place. A process killed at any moment leaves at most a
hidden temporary file that no reader takes for a record.

Status lines (for the script that catches the exception to print):
  ERROR BAD_RECORD <file>                                    BadRecord (its .path): a record stayed unreadable
                                                             for 2 seconds, or has an unknown v or kind
  ERROR BAD_SETTING <name>=<value> (allowed <low>..<high>)   BadSetting: a setting is no integer or out of range
Exit codes: none of its own.
"""
import datetime
import fcntl
import json
import os
import re
import tempfile
import time
from pathlib import Path

RECORD_V = 1
OUTBOX_KINDS = ("SAY", "NOTIFY", "RELAY", "PROMPT", "SWITCH", "LANDING", "DONE", "FATAL", "ERROR")
AWAITING_KINDS = ("RELAY", "PROMPT", "LANDING")  # the user must answer these
# taken-over is the one kind the driver writes itself, when a fallback takes a relay over
# (stations.rule_fallback_first): it answers the relay, so that the session no longer sees it as open.
INBOX_KINDS = ("reply-file", "reply-word", "landed", "message", "after-limit", "stop", "fallback", "attach",
               "taken-over")
STOP_REASONS = ("needs-user", "done", "paused", "unattended", "limit", "error", "fatal")  # driver.json's "reason"
SESSION_LOCK = ".session.lock"  # the session commands and the driver's take-over of a relay share this lock
READ_GRACE, READ_RETRY = 2.0, 0.1  # seconds a record that does not parse is taken to be still on its way
_RECORD_NAME = re.compile(r"([0-9]{4,})\.json")

# name: (default, lowest, highest). All are seconds. They are settings and not constants so that the tests, which run
# the driver as a separate process, can use short values.
SETTINGS = {
    "LISTEN_GRACE": (600, 1, 3600),
    "WAIT_HOLD": (6900, 1, 7200),
    "USAGE_WAIT_MAX": (21600, 0, 691200),
    "USAGE_RESET_MARGIN": (60, 0, 600),
    "OVERLOAD_RETRY_SECONDS": (300, 1, 3600),
}


class BadRecord(Exception):
    """The record file at .path cannot be read, or has an unknown v or kind."""

    def __init__(self, path):
        super().__init__(f"ERROR BAD_RECORD {path}")
        self.path = path


class BadSetting(Exception):
    """A setting's value is not allowed. The message is the whole status line."""


def setting(name, state, environ=None):
    """The setting's value: the environment's if set and non-empty, else the state's, else the default. A value that
    is not an integer or is outside the range raises BadSetting; nothing is clamped."""
    default, low, high = SETTINGS[name]
    environ = os.environ if environ is None else environ
    for source in (environ, state):
        raw = source.get(name)
        if raw is not None and raw != "":
            break
    else:
        return default
    try:
        value = int(str(raw))
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        shown = " ".join(str(raw).splitlines())  # a status line is one line
        raise BadSetting(f"ERROR BAD_SETTING {name}={shown} (allowed {low}..{high})")
    return value


def check_settings(state, environ=None):
    """Raise BadSetting for the first setting whose value is not allowed."""
    for name in SETTINGS:
        setting(name, state, environ)


def _temp_file(path, text):
    """A new temporary file beside path holding text. Its hidden name is never taken for a record."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def _write_whole(path, text):
    """Replace path with text, so that a reader sees the old content or the new and never a part of either."""
    path = Path(path)
    tmp = _temp_file(path, text)
    try:
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _box(run_dir, name):
    """The outbox or inbox folder, made on first use. A run folder that is gone is not made again."""
    box = Path(run_dir) / name
    box.mkdir(exist_ok=True)
    return box


def _numbers(box):
    """The numbers of the records in a box, in no order."""
    try:
        names = os.listdir(box)
    except FileNotFoundError:
        return []
    return [int(m.group(1)) for m in map(_RECORD_NAME.fullmatch, names) if m]


def _record_path(box, n):
    return box / f"{n:04d}.json"


def _read_record(path, kinds):
    deadline = time.monotonic() + READ_GRACE
    while True:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            break
        except (OSError, ValueError):
            if time.monotonic() >= deadline:
                raise BadRecord(path) from None
            time.sleep(READ_RETRY)
    if not isinstance(record, dict) or record.get("v") != RECORD_V or record.get("kind") not in kinds:
        raise BadRecord(path)
    return record


def _after(box, n, kinds):
    listed = set(_numbers(box))
    records = []
    for k in range(n + 1, max(listed, default=n) + 1):
        path = _record_path(box, k)
        # A listing made while records are being added can show a later one and miss an earlier one. A reader that
        # skipped it would never come back for it, so each number the listing lacks is looked up by name.
        if k in listed or path.exists():
            records.append(_read_record(path, kinds))
    return records


def emit(run_dir, kind, *args):
    """Write the next outbox item and return its number. Only the driver calls this, so there is one writer."""
    if kind not in OUTBOX_KINDS:
        raise ValueError(f"unknown outbox kind {kind!r}")
    box = _box(run_dir, "outbox")
    n = max(_numbers(box), default=0) + 1
    record = {"v": RECORD_V, "n": n, "kind": kind, "args": [str(a) for a in args], "awaits": kind in AWAITING_KINDS,
              "at": _now_iso()}
    _write_whole(_record_path(box, n), json.dumps(record))
    return n


def outbox_after(run_dir, n):
    """Every outbox item numbered above n, in order."""
    return _after(Path(run_dir) / "outbox", n, OUTBOX_KINDS)


def request(run_dir, kind, args=(), session="", answers=None):
    """Write a request for the driver under the next free inbox number and return the number. answers is the number
    of the outbox item this request answers, and session a label for the record only."""
    if kind not in INBOX_KINDS:
        raise ValueError(f"unknown inbox kind {kind!r}")
    box = _box(run_dir, "inbox")
    record = {"v": RECORD_V, "n": 0, "kind": kind, "args": [str(a) for a in args], "session": session,
              "answers": answers, "at": _now_iso()}
    n = max(_numbers(box), default=0) + 1
    while True:
        record["n"] = n
        tmp = _temp_file(_record_path(box, n), json.dumps(record))
        try:
            os.link(tmp, _record_path(box, n))  # unlike a rename, a link fails when the name is already taken
            return n
        except FileExistsError:
            n += 1
        finally:
            os.unlink(tmp)


def inbox_after(run_dir, n):
    """Every inbox item numbered above n, in order."""
    return _after(Path(run_dir) / "inbox", n, INBOX_KINDS)


def open_question(run_dir):
    """What the user is being asked: the highest-numbered outbox item that awaits an answer and that no inbox item
    answers, or None. The two boxes are the only record of this."""
    # The outbox is read first: a question and its answer added between the two reads are then both missed, whereas
    # the other order could report a question that is already answered.
    items = outbox_after(run_dir, 0)
    answered = {r.get("answers") for r in inbox_after(run_dir, 0)}
    return next((r for r in reversed(items) if r.get("awaits") and r.get("n") not in answered), None)


def answer_for(run_dir, n):
    """The first inbox item that answers outbox item n, or None."""
    return next((r for r in inbox_after(run_dir, 0) if r.get("answers") == n), None)


def _read_json_object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_driver(run_dir, **fields):
    """Replace driver.json with these fields."""
    _write_whole(Path(run_dir) / "driver.json", json.dumps({**fields, "v": RECORD_V}))


def read_driver(run_dir):
    """driver.json, or None when it is missing or unreadable. It does not say whether a driver is alive."""
    return _read_json_object(Path(run_dir) / "driver.json")


def lock_held(lock):
    """Whether anyone holds an exclusive flock on the file (a driver, a loop script, a watch: common._FileLock). The
    look is a shared flock, which only an exclusive one refuses: so commands that look at the same moment (wait
    looks twice a second) never take each other for a holder, as two exclusive looks would."""
    lock = Path(lock)
    if not lock.exists():
        return False
    try:
        with lock.open("a+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        pass
    return False


def driver_pid(run_dir):
    """The pid driver.json names while the run's driver lock is held, else None. Only the lock says that a driver is
    alive: the kernel releases it when the process dies, while the files stay."""
    if not lock_held(Path(run_dir) / ".driver.lock"):
        return None
    pid = (read_driver(run_dir) or {}).get("pid")
    return pid if type(pid) is int and pid > 0 else None


def read_listener(run_dir):
    """The listening sessions' generation and the time of the last beat; zeros when .listener is missing or
    unreadable."""
    record = _read_json_object(Path(run_dir) / ".listener")
    try:
        return {"gen": int(record["gen"]), "beat": float(record["beat"])}
    except (TypeError, KeyError, ValueError, OverflowError):
        return {"gen": 0, "beat": 0.0}


def _change_listener(run_dir, add, now):
    run_dir = Path(run_dir)
    # wait beats while attach raises the generation: without a lock between the read and the write, a beat could put
    # the old generation back. Readers need no lock, since the file is replaced whole.
    with (run_dir / ".listener.lock").open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        gen = read_listener(run_dir)["gen"] + add
        beat_at = float(time.time() if now is None else now)
        _write_whole(run_dir / ".listener", json.dumps({"gen": gen, "beat": beat_at}))
    return gen


def beat(run_dir, now=None):
    """Say that a session is listening now. The generation stays."""
    _change_listener(run_dir, 0, now)


def bump_generation(run_dir, now=None):
    """Add 1 to the listener's generation, with a beat, and return the new generation."""
    return _change_listener(run_dir, 1, now)


def outbox_pos(run_dir):
    """The number of the last outbox item delivered to a session; 0 when none was."""
    try:
        return int((Path(run_dir) / ".outbox.pos").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0


def set_outbox_pos(run_dir, n):
    _write_whole(Path(run_dir) / ".outbox.pos", str(int(n)))
