"""The driver's routes and stations: what it does with each status line a loop, probe.py or run_director.py returns.

A library: autopilot.py imports it, and its registrations in driver.py's tables (STATIONS, PROMPTS, RULES,
DELIVERIES) happen on import. references/driver.md describes each station for a human reader.

Routes are data (ROUTES): (source, first word of the status line) -> handler(driver, line). A status with no row is
emitted as `ERROR UNROUTED <source> <line>` and the driver stops; nothing is guessed. Every line is split with
common.result_words, which undoes the double quotes run_director.py puts around a path with a space; a path at the
end of a line that is not quoted (probe.py's, a saved result's) is read with common.rest_path.

Every loop and Flight Director call goes through common.call, with a new Run, Design or Prober object each time.

Status lines it emits (outbox items, through the driver):
  RELAY <path>, NOTIFY <path>      a file the Flight Director wrote, as its path; no file it wrote is rewritten
  PROMPT <file> <word>...          a question of the driver's own (driver.ask)
  FATAL <file>                     a test launch failed: <file> holds probe.py's failure file and one line more
  ERROR <what>                     ERROR UNROUTED <source> <line>, ERROR BAD_USAGE <source>: <line>, or a loop's ERROR
State keys it writes: those of a Flight Director call (JOB_RETRIES, FALLBACKS, WAITING_ON, OPEN_RELAY,
OPEN_USAGE_PROMPT, LAST_DIRECTOR_OP, LAST_DIRECTOR_ARG, LAST_DIRECTOR_RESULT), USAGE_RETRY_CALL (the call a retry
after a usage limit repeats), DOCS_MOVED and PENDING_MESSAGES.
"""
import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I drops the script dir from sys.path
import common  # noqa: E402
import driver  # noqa: E402
import probe as probe_loop  # noqa: E402
import run_director  # noqa: E402
from common import result_words, rest_path  # noqa: E402

# (source, first word of a status line) -> handler(driver, line). Sources: director, probe, design, task, finish.
ROUTES = {}
# The first word of a retry string (usage) -> repeat(driver, rest): the call to make again after a usage limit.
RETRY_CALLS = {}

# The jobs that run on GROUND_CREW_PAIR after plan approval once Step 3 has test-launched it ("Flight Director job
# models" in references/capsule-communicator.md); every other job runs on ROLE_DIRECTOR.
GROUND_CREW_JOBS = ("fix-meta", "pr", "jira-close", "report")


def _first_word(line):
    words = result_words(line)
    return words[0] if words else ""


def _after(line, word):
    """The text of line after its first occurrence of word, unchanged."""
    return line.partition(word)[2].strip()


# -- routing

def route(driver_, source, code, line, again=None):
    """Hand a status line to its route. again() repeats the call that printed it, for ERROR NOT_PROBED."""
    if line.startswith("bad usage"):  # every loop's exit 64: the driver built a wrong call, a fault to show
        driver_.emit("ERROR", f"BAD_USAGE {source}: {line}")
        raise driver.Stop("error")
    words = result_words(line)
    word = words[0] if words else ""
    if words[:2] == ["ERROR", "NOT_PROBED"] and len(words) > 2 and again is not None:
        probe(driver_, "pair", words[2])  # a failed test launch is FATAL; it does not come back here
        again()
        return
    handler = ROUTES.get((source, word))
    if handler is None:
        driver_._unrouted(f"{source} {line}")
    if word != "ERROR":
        driver_.settled()
    handler(driver_, line)


def _error(driver_, line):
    driver_.emit("ERROR", line.removeprefix("ERROR").strip())
    raise driver.Stop("error")


# -- the Flight Director

def job_pair(r, job):
    """The pair a Flight Director job runs on."""
    if r.get("PHASE") != "design" and job in GROUND_CREW_JOBS and r.get("STEP3_PROBED") == "yes":
        return r.need("GROUND_CREW_PAIR")
    return r.need("ROLE_DIRECTOR")


def director(driver_, op, job=None, input=None, file=None, keep_open=None, spec=None):
    """One Flight Director call (run_director.run_cmd) and the routing of its result."""
    r = driver_.state()
    named = job if op in ("start", "send") and job else r.get("LAST_JOB")
    pair = job_pair(r, named)
    if op in ("start", "send"):
        r.log(f"Flight Director job {named} ({pair})")
    ns = argparse.Namespace(op=op, state=str(driver_.state_path), pair=pair, job=None if spec else job,
                            input=None if spec else input, spec=spec, keep_open=bool(keep_open), file=file)
    code, line, _ = common.call(lambda events: run_director.run_cmd(ns))
    driver_.director_call = {"op": op, "spec": spec, "file": file}
    route(driver_, "director", code, line,
          again=lambda: director(driver_, op, job=job, input=input, file=file, keep_open=keep_open, spec=spec))


def send_job(driver_, job, input):
    """Send a Flight Director job: to the design conversation while there is one, else to a new Flight Director."""
    r = driver_.state()
    if r.get("PHASE") == "design" and r.get("DIRECTOR_CONVERSATION_ID"):
        director(driver_, "send", job=job, input=input)
    else:
        director(driver_, "start", job=job, input=input, keep_open=r.get("PHASE") == "design")


def _director_settled(driver_, line):
    driver_.state().set(JOB_RETRIES=0, FALLBACKS=0, OPEN_RELAY=None, OPEN_USAGE_PROMPT=None, LAST_DIRECTOR_OP=None,
                        LAST_DIRECTOR_ARG=None, LAST_DIRECTOR_RESULT=None)
    director_result(driver_, rest_path(result_words(line), 1))


def _director_relay(driver_, line):
    # run_director has set OPEN_RELAY and LAST_DIRECTOR_RESULT.
    driver_.state().set(WAITING_ON="user", OPEN_USAGE_PROMPT=None, LAST_DIRECTOR_OP=None, LAST_DIRECTOR_ARG=None)
    driver_.emit("RELAY", result_words(line)[1])
    raise driver.Stop("needs-user")


def _director_notify(driver_, line):
    driver_.emit("NOTIFY", result_words(line)[1])
    director(driver_, "notify-ack")


def _director_usage(driver_, line):
    call = getattr(driver_, "director_call", None) or {}
    op = call.get("op", "")
    r = driver_.state()
    arg = (call.get("spec") or r.get("LAST_DIRECTOR_SPEC")) if op in ("start", "send") else call.get("file")
    r.set(LAST_DIRECTOR_OP=op, LAST_DIRECTOR_ARG=arg or "")
    usage(driver_, "The Flight Director", _after(line, "USAGE_LIMIT"), retry="director")


def _director_lost(driver_, line):
    director_failed(driver_)


def director_result(driver_, saved):
    """Act on a settled Flight Director result by its first line and where the run is."""
    driver_._unrouted(f"result {' '.join(common.first_words(saved))}")


def director_failed(driver_):
    """A Flight Director call that was lost, failed, or returned a result no route takes."""
    driver_._unrouted("director failed")


def _repeat_director(driver_, rest):
    r = driver_.state()
    op, arg = r.get("LAST_DIRECTOR_OP"), r.get("LAST_DIRECTOR_ARG") or None
    if op in ("start", "send"):
        director(driver_, op, spec=arg, keep_open=op == "start" and r.get("PHASE") == "design")
    elif op == "reply":
        director(driver_, "reply", file=arg)
    elif op == "notify-ack":
        director(driver_, "notify-ack")
    else:
        driver_._unrouted(f"retry director {op}")


# -- test launches

INTAKE_FAILED = "The test launch of {pair} failed, so the run stops here."


def probe(driver_, set_name, one=None, if_changed=False, failed=INTAKE_FAILED):
    """One probe.py call (probe.run_advance) and the routing of its status. Returns once every pair of the set is
    probed; a failed launch is FATAL with the line failed (its {pair} filled in)."""
    driver_.probe_call = {"set": set_name, "one": one, "failed": failed}
    code, line, _ = common.call(
        lambda events: probe_loop.run_advance(common.Run(driver_.state_path), set_name, one, False, if_changed))
    route(driver_, "probe", code, line)


def fatal_probe(driver_, line, text):
    """PROBE_FAILED <pair> <file>: a file with <file>'s contents and then text is emitted as FATAL."""
    words = result_words(line)
    failure = Path(rest_path(words, 2))
    try:
        body = failure.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        body = f"(the failure file {failure} could not be read: {e})\n"
    out = common.next_free(driver_.run_dir / "results", "fatal-{n}.md")
    out.write_text(f"{body.rstrip(chr(10))}\n\n{text}\n", encoding="utf-8")
    driver_.emit("FATAL", str(out))
    raise driver.Stop("fatal")


def _probe_call(driver_):
    return getattr(driver_, "probe_call", None) or {"set": "", "one": None, "failed": INTAKE_FAILED}


def _probe_failed(driver_, line):
    words = result_words(line)
    fatal_probe(driver_, line, _probe_call(driver_)["failed"].format(pair=words[1] if len(words) > 1 else "?"))


def _probe_usage(driver_, line):
    call = _probe_call(driver_)
    pair = result_words(line)[1]
    retry = f"probe pair {call['one']}" if call["set"] == "pair" else f"probe {call['set']}"
    usage(driver_, f"The test launch of {pair}", _after(line, pair), retry=retry)


def _probe_fix_meta(driver_, line):
    if _probe_call(driver_)["set"] != "step3":
        driver_._unrouted(f"probe {line}")
    _meta_failed(driver_, rest_path(result_words(line), 1))


def _meta_failed(driver_, file):
    """The plan failed its validation (set-up item 6), or a pair it names failed its test launch (item 7)."""
    driver_._unrouted(f"probe FIX_META {file}")


def _repeat_probe(driver_, rest):
    set_name, _, one = rest.partition(" ")
    probe(driver_, set_name, one or None)


def station_intake(driver_):
    """STEP 1 probe: test-launch the picks, then start the Flight Director on its first job, kept open."""
    probe(driver_, "step1")
    r = driver_.state()
    r.set(STEP="2 design")
    send_job(driver_, r.get("FIRST_JOB") or "start", r.get("FIRST_JOB_INPUT") or "none")


# -- usage limits

def usage(driver_, who, detail, retry):
    """A usage limit stopped a call: ask the user, and record which call a retry repeats."""
    driver_.state().set(USAGE_RETRY_CALL=retry)
    driver_.ask("usage", common.usage_prompt(who, detail), common.USAGE_REPLIES)


def repeat_call(driver_, retry):
    """Make the call a retry string names again."""
    first, _, rest = str(retry or "").partition(" ")
    repeat = RETRY_CALLS.get(first)
    if repeat is None:
        driver_._unrouted(f"retry {retry}")
    repeat(driver_, rest)


ROUTES.update({
    ("director", "RESULT"): _director_settled,
    ("director", "RELAY"): _director_relay,
    ("director", "NOTIFY"): _director_notify,
    ("director", "LOST"): _director_lost,
    ("director", "FAILED"): _director_lost,
    ("director", "USAGE_LIMIT"): _director_usage,
    ("director", "ERROR"): _error,
    ("probe", "PROBED"): lambda driver_, line: None,
    ("probe", "PROBE_FAILED"): _probe_failed,
    ("probe", "USAGE_LIMIT"): _probe_usage,
    ("probe", "FIX_META"): _probe_fix_meta,
    ("probe", "ERROR"): _error,
})
RETRY_CALLS.update({"director": _repeat_director, "probe": _repeat_probe})
driver.STATIONS.update({"1": station_intake})


def _deliver_relay(driver_, question, answer):
    """The user answered a relay: the answer goes to the conversation that asked."""
    driver_.state().set(OPEN_RELAY=None, LAST_DIRECTOR_RESULT=None, WAITING_ON="director")
    director(driver_, "reply", file=(answer.get("args") or [""])[0])


driver.DELIVERIES[("RELAY", "reply-file")] = _deliver_relay
