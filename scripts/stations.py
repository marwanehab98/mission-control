"""The driver's routes and stations: what it does with each status line a loop, probe.py or run_director.py returns,
and what each step of a run does.

A library: autopilot.py imports it, and its registrations in driver.py's tables (STATIONS, PROMPTS, RULES,
DELIVERIES) happen on import. references/driver.md describes each station for a human reader.

Routes are data (ROUTES): (source, first word of the status line) -> handler(driver, line), the sources director,
probe, design, task and finish. A status with no row is emitted as `ERROR UNROUTED <source> <line>` and the driver
stops; nothing is guessed. RESULT_ROWS routes a Flight Director's result by its word and where the run is. A line is
split with common.result_words, which undoes the double quotes run_director.py puts around a path with a space; a
path at the end of a line that is not quoted (probe.py's, a saved result's) is read with common.rest_path or taken
as the rest of the line, and the file of a loop's PROMPT is told from its reply words by what is there.

Every loop and Flight Director call goes through common.call, with a new Run, Design, Prober, Loop or Finish object
each time. A route that goes on into the task loop or the final checks (a result the loop asked for, QUEUE_EMPTY,
RUN_QUEUE) hands that call to Driver.then instead of making it.

Status lines it emits (outbox items, through the driver):
  SAY <text>                       a task merged, the plan approved and where to follow it, a pause the user replied,
                                   or what a script said that does not stop the run (base-drift.sh, remove-impl,
                                   costs.py, git branch -d)
  RELAY <path>, NOTIFY <path>      a file the Flight Director wrote, as its path; no file it wrote is rewritten
  PROMPT <file> <word>...          a loop's question as it wrote it, or one of the driver's own (driver.ask)
  SWITCH                           the user asked at a usage-limit prompt to change the picks
  SAY "Usage limit on <pair>. ..." the run waits for a limit's reset and then retries the interrupted step
  LANDING <file>                   the session is to land the branch: <file> is <RUN_DIR>/landing.txt, KEY=VALUE lines
                                   VERIFY_LOG, MODE (pr|no-remote), PUSH_NOW (yes|no) and, after the pr job, PR_READY
  DONE <path>                      the run is over; <path> is the closing report
  FATAL <file>                     a test launch failed: <file> holds probe.py's failure file and one line more
  ERROR <what>                     ERROR UNROUTED <source> <line>, ERROR BAD_USAGE <source>: <line>, a loop's ERROR,
                                   or a step that failed (init-impl, the baseline, base-drift.sh)
Exit codes: none of its own; driver.json records why a driver stopped (driver.py).

State keys it writes: STEP and PHASE (the set-up's, "5 <item>" in landing, done); those of a Flight Director call
(JOB_RETRIES, FALLBACKS, WAITING_ON, OPEN_RELAY, OPEN_USAGE_PROMPT, LAST_DIRECTOR_OP, LAST_DIRECTOR_ARG,
LAST_DIRECTOR_RESULT, DIRECTOR_PAIR, DIRECTOR_RESUMED, and the LAST_DIRECTOR_SPEC of a resume); DELIVERED_ANSWER (a
relay a requested fallback takes over, or whose reply a Flight Director call has taken); DIRECTOR_CONVERSATION_ID and IMPL_CONVERSATION_ID_<id> (a conversation a
worker that did not settle left, recorded as a driver starts); the set-up's
(FLIGHT_MANIFEST and the values it holds, BASELINE_OK, BASELINE_FAILS, META_FAILS, BASELINE_PENDING and META_PENDING
(the input of a set-up job whose result has not come yet), STEP3_PROBED), SWITCH_PROBE and
RESUME_PROBE_OWED (cleared once its test launch passed); those of a usage limit: USAGE_RETRY_CALL (the call a retry
repeats), USAGE_LAST_STEP (the step the retries are counted against), USAGE_AUTO_RETRIES and USAGE_WAIT_UNTIL (usage);
DOCS_MOVED and PENDING_MESSAGES; and landing's VERIFY_LOG and BASE_DRIFT_OK.
"""
import argparse
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I drops the script dir from sys.path
import common  # noqa: E402
import driver  # noqa: E402
import probe as probe_loop  # noqa: E402
import run_design  # noqa: E402
import runbox  # noqa: E402
import run_director  # noqa: E402
import run_finish  # noqa: E402
import run_task  # noqa: E402
from common import result_words, rest_path  # noqa: E402
from run_director import quote_path  # noqa: E402

# (source, first word of a status line) -> handler(driver, line). Sources: director, probe, design, task, finish.
ROUTES = {}
# The first word of a retry string (usage) -> repeat(driver, rest): the call to make again after a usage limit.
RETRY_CALLS = {}

# The jobs that run on GROUND_CREW_PAIR after plan approval once the set-up has test-launched it ("A Flight Director
# call" in references/driver.md); every other job runs on ROLE_DIRECTOR.
GROUND_CREW_JOBS = ("fix-meta", "pr", "jira-close", "report")


def _first_word(line):
    words = result_words(line)
    return words[0] if words else ""


def _after(line, word):
    """The text of line after its first occurrence of word, unchanged."""
    return line.partition(word)[2].strip()


# -- routing

def route(driver_, source, code, line, again=None, settle=True):
    """Hand a status line to its route. again() repeats the call that printed it, for ERROR NOT_PROBED. A status other
    than ERROR settles the step (Driver.settled), unless settle is false."""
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
    if word != "ERROR" and settle:
        limited = word == "USAGE_LIMIT" or (word == "PROMPT" and _prompt_parts(line)[1] == common.USAGE_REPLIES)
        driver_.settled(limited, stopped=word in ("PAUSED", "SWITCH"))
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


def director(driver_, op, job=None, input=None, file=None, keep_open=None, spec=None, held=None, sent=None):
    """One Flight Director call (run_director.run_cmd) and the routing of its result. Where the owed test launch would
    hold the call's worker back, it is made before the call (_owed_launch_first). held() is called when the call is not
    made (that launch did not pass) or its worker is held back before it starts (common.Halt). sent() is called once
    the call has returned, before its result is routed, unless it returned ERROR NOT_PROBED, which is made again."""
    if not _owed_launch_first(driver_):
        if held:
            held()
        return
    r = driver_.state()
    named = job if op in ("start", "send") and job else r.get("LAST_JOB")
    pair = job_pair(r, named)
    if op == "start":
        # A new conversation replaces the old one. Left behind (a start that is held back records none), the old one
        # would be taken for one started on this pair, and resumed on it.
        tag = str(r.get("WORKER_TAG") or "")
        gone = {"WORKER_CONV": None, "WORKER_TAG": None} if tag.startswith("director-") else {}
        r.set(DIRECTOR_CONVERSATION_ID=None, **gone)
    if op in ("start", "send"):
        r.set(DIRECTOR_PAIR=pair)  # before the call: a driver killed during it must find it (_resume_director)
        r.log(f"Flight Director job {named} ({pair})")
    ns = argparse.Namespace(op=op, state=str(driver_.state_path), pair=pair, job=None if spec else job,
                            input=None if spec else input, spec=spec, keep_open=bool(keep_open), file=file)
    try:
        code, line, _ = common.call(lambda events: run_director.run_cmd(ns))
    except common.Halt:
        if held:
            held()
        raise
    if result_words(line)[:2] != ["ERROR", "NOT_PROBED"]:
        if sent:
            sent()
        if _first_word(line) != "USAGE_LIMIT":
            # The call returned: no retry of it is due (rule_saved_result makes a recorded reply again). A limit
            # records it afresh (_director_usage).
            driver_.state().set(LAST_DIRECTOR_OP=None, LAST_DIRECTOR_ARG=None)
    if op == "start" and job == "resume" and _first_word(line) != "ERROR":
        # Counted once it has run: one that was held back was not lost.
        driver_.state().incr("FALLBACKS")
        if driver_.fallback_requested:
            # The fallback a request asked for has run. What its result leads to (the job sent again, the design
            # workers after it) is the run going on, and a driver stopped there must not start another fallback.
            driver_.fallback_requested = False
    driver_.director_call = {"op": op, "spec": spec, "file": file}
    route(driver_, "director", code, line,
          again=lambda: director(driver_, op, job=job, input=input, file=file, keep_open=keep_open, spec=spec,
                                 held=held, sent=sent))


def _starts_design(r, job):
    """Whether a Flight Director started on job in the design phase knows it is one: references/flight-director.md
    takes a first job other than start, resume or prepare-plan for one started after plan approval, which reads the
    flight manifest and the plan. The report is written from the mission log either way."""
    return job in (r.get("FIRST_JOB") or "start", "start", "resume", "prepare-plan", "report")


def send_job(driver_, job, input):
    """Send a Flight Director job: to the design conversation while there is one, else to a new Flight Director. In
    the design phase with no conversation (a switch of the Flight Director pick dropped it), a job that starts none
    goes after a fallback instead, which takes the design over from the relay files and sends it again."""
    r = driver_.state()
    design = r.get("PHASE") == "design"
    if design and r.get("DIRECTOR_CONVERSATION_ID"):
        director(driver_, "send", job=job, input=input)
    elif design and not _starts_design(r, job):
        # Recorded as run_director records a job it builds: the fallback's RESUMED sends LAST_JOB again.
        r.set(LAST_JOB=job, LAST_JOB_INPUT=input)
        r.log(f"Flight Director job {job}: no design conversation is open, so a fallback takes the design over first")
        director_failed(driver_)
    else:
        director(driver_, "start", job=job, input=input, keep_open=design)


def _director_settled(driver_, line):
    # WAITING_ON goes too: no job is open now, which rule 11 waits for. JOB_RETRIES stays: a result no row takes is
    # a failure of the job that counts (director_result).
    driver_.state().set(OPEN_RELAY=None, OPEN_USAGE_PROMPT=None, LAST_DIRECTOR_OP=None,
                        LAST_DIRECTOR_ARG=None, LAST_DIRECTOR_RESULT=None, WAITING_ON=None)
    director_result(driver_, rest_path(result_words(line), 1))


def _director_relay(driver_, line):
    # run_director has set OPEN_RELAY and LAST_DIRECTOR_RESULT. A question for the user is the job getting somewhere,
    # so no fallbacks in a row any more.
    driver_.state().set(FALLBACKS=0, WAITING_ON="user", OPEN_USAGE_PROMPT=None, LAST_DIRECTOR_OP=None,
                        LAST_DIRECTOR_ARG=None)
    driver_.emit("RELAY", result_words(line)[1])
    raise driver.Stop("needs-user")


def _director_notify(driver_, line):
    driver_.state().set(OPEN_RELAY=None)  # the conversation has gone on: it has the answer to any relay it asked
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


def _design(r):
    return r.get("PHASE") == "design"


def _step_starts(name):
    return lambda r: str(r.get("STEP") or "").split()[:1] == [name]


def _at(step):
    return lambda r: r.get("STEP") == step


def _noted(driver_, saved, words):
    r = driver_.state()
    waiting, sent = driver.pending_messages(r), r.get("LAST_JOB_INPUT")
    if sent in waiting:  # only what was sent: a 1.6.0 session's own message is on no list
        waiting.remove(sent)
    r.set(PENDING_MESSAGES=driver.join_messages(waiting), DOCS_MOVED="yes")


def _resumed(driver_, saved, words):
    r = driver_.state()
    send_job(driver_, r.need("LAST_JOB"), r.get("LAST_JOB_INPUT") or "none")


def _names_file(words):
    """Whether the result names an existing file after its word."""
    path = rest_path(words, 2)
    return bool(path) and Path(path).is_file()


def _names_files(words):
    """Whether the result names at least one file after its word, and every one exists (PR_READY's title and body,
    or its multi-repo manifest)."""
    return len(words) > 2 and all(Path(w).is_file() for w in words[2:])


# The words whose result hands a file on (to a loop, the set-up, the session or the user): a result that names no
# file, or one that is not there, is a result no row takes. Taken, it would go on with nothing: a loop that asked
# for an answer asks again, for ever, and a report or a landing would show an empty path.
RESULT_FILES = {"ANSWER": _names_file, "PLAN_APPROVED": _names_file, "PR_READY": _names_files,
                "REPORT": _names_file}

ANY = object()  # a row for every word: the loop that asked for the job judges the line itself
# The rows of director_result: (word after RESULT:, where the run must be, action(driver, saved, words)). The first
# row whose word and place match acts.
RESULT_ROWS = [
    ("NOTED", lambda r: r.get("LAST_JOB") == "user-message", _noted),
    ("RESUMED", _design, _resumed),
    ("NEED", _design, lambda driver_, saved, words: design_advance(driver_, result_path=saved)),
    ("COMMITTED", _design, lambda driver_, saved, words: design_advance(driver_, result_path=saved)),
    ("ANSWER", _step_starts("run_design"),
     lambda driver_, saved, words: design_advance(driver_, answer_path=rest_path(words, 2))),
    ("PLAN_APPROVED", lambda r: _design(r), lambda driver_, saved, words: _plan_approved(driver_, saved, words)),
    ("FLIGHT_MANIFEST_FIXED", lambda r: r.get("STEP") == "3 setup",
     lambda driver_, saved, words: _manifest_fixed(driver_, saved, words)),
    ("META_FIXED", lambda r: r.get("STEP") == "3 setup",
     lambda driver_, saved, words: _meta_fixed(driver_, saved, words)),
    ("STOP", lambda r: r.get("STEP") == "3 setup", lambda driver_, saved, words: _stop_asked(driver_, saved, words)),
    ("ANSWER", _step_starts("run_task"),
     lambda driver_, saved, words: driver_.then(task_advance, answer_path=rest_path(words, 2))),
    (ANY, _step_starts("run_task"), lambda driver_, saved, words: driver_.then(task_advance, director_result=saved)),
    ("ANSWER", _step_starts("run_finish"),
     lambda driver_, saved, words: driver_.then(finish_advance, answer_path=rest_path(words, 2))),
    (ANY, _step_starts("run_finish"),
     lambda driver_, saved, words: driver_.then(finish_advance, director_result=saved)),
    ("PR_READY", _at("5 4"), lambda driver_, saved, words: _emit_landing(driver_, pr_ready=words[2:])),
    ("JIRA_DONE", _at("5 5"), lambda driver_, saved, words: _jira_done(driver_, saved)),
    ("REPORT", _at("5 7"), lambda driver_, saved, words: _reported(driver_, words)),
]


def director_result(driver_, saved):
    """Act on a settled Flight Director result by its first line, RESULT: <WORD> ..., and where the run is. A result
    no row takes is a failed Flight Director call."""
    words = common.first_words(saved)
    word = words[1] if len(words) > 1 and words[0] == "RESULT:" else ""
    r = driver_.state()
    if not RESULT_FILES.get(word, lambda words: True)(words):
        word = ""
    # A user-message job ends in NOTED; no loop asked for anything else it returns. A fallback's RESUMED leaves
    # LAST_JOB as it was, so it may come while LAST_JOB is user-message.
    if r.get("LAST_JOB") == "user-message" and word not in ("NOTED", "RESUMED"):
        word = ""
    for row_word, where, action in RESULT_ROWS:
        if word and row_word in (word, ANY) and where(r):
            # The job got somewhere, which ends its failures (JOB_RETRIES) and the fallbacks in a row. A fallback's
            # RESUMED says only that it read the documents: were it to end the fallbacks, a job that always loses its
            # Flight Director would never have the user asked. A result no row takes ends neither: it is a failure
            # itself.
            r.set(JOB_RETRIES=0, **({} if row_word == "RESUMED" else {"FALLBACKS": 0}))
            action(driver_, saved, words)
            return
    r.log(f"Flight Director result not taken here (STEP={r.get('STEP', '')}): {' '.join(words)[:200]}")
    director_failed(driver_)


FAILED_TWICE = 'The Flight Director failed twice on job {job}. Reply "retry" to try again, or "stop" to stop the run.'
FALLBACK_LIMIT = 3  # the fallback that would be this one in a row is not started: the user is asked
LOST_REPEATEDLY = ('The Flight Director was lost three times in a row. Reply "retry" to start another, or "stop" to '
                   'end the run.')


def director_failed(driver_):
    """A Flight Director call that was lost, failed, or returned a result no route takes. In the design phase a
    fallback Flight Director takes over the conversation ("Flight Director lost"), and instead of a third in a row
    the user is asked; after plan approval the job is sent once more, and a second failure asks the user ("A fresh
    Flight Director fails")."""
    r = driver_.state()
    if _design(r):
        if int(r.get("FALLBACKS") or 0) + 1 >= FALLBACK_LIMIT:
            driver_.ask("fallbacks", LOST_REPEATEDLY, ["retry", "stop"])
        # run_director.py leaves LAST_JOB and LAST_JOB_INPUT as they are for job resume: RESUMED sends that job again.
        relay = r.get("OPEN_RELAY")
        director(driver_, "start", job="resume", input=f"open-relay={relay}" if relay else "none", keep_open=True)
        return
    job = r.need("LAST_JOB")
    if r.incr("JOB_RETRIES") < 2:
        send_job(driver_, job, r.get("LAST_JOB_INPUT") or "none")
        return
    driver_.ask("director-failed", FAILED_TWICE.format(job=job), ["retry", "stop"])


def _failed_twice_answered(driver_, word):
    if word == "retry":
        r = driver_.state()
        r.set(JOB_RETRIES=0)
        send_job(driver_, r.need("LAST_JOB"), r.get("LAST_JOB_INPUT") or "none")
    elif word == "stop":
        driver_.stop_requested = True
    else:
        driver_._unrouted(f"prompt director-failed {word}")


def _fallbacks_answered(driver_, word):
    if word == "retry":
        driver_.state().set(FALLBACKS=0)
        director_failed(driver_)
    elif word == "stop":
        driver_.stop_requested = True
    else:
        driver_._unrouted(f"prompt fallbacks {word}")


RESUMED_SPEC = "You were interrupted while working on this job. Carry on with it.\n\n"


def _resume_director(driver_):
    """Resume the conversation of a design-phase Flight Director that was interrupted, once for each job, with the
    job's spec. Returns False when there is none to resume: no job or conversation is known, the conversation was
    started on another pair, or this job's resume was tried already. A resume that fails ends in director_failed,
    as any call does."""
    r = driver_.state()
    job, text = r.get("LAST_JOB"), r.get("LAST_JOB_INPUT") or "none"
    conv = r.get("DIRECTOR_CONVERSATION_ID") or (
        r.get("WORKER_CONV") if str(r.get("WORKER_TAG") or "").startswith("director-") else None)
    mark = f"{job}:{text}"
    if not job or not conv or r.get("DIRECTOR_PAIR") != r.get("ROLE_DIRECTOR") or r.get("DIRECTOR_RESUMED") == mark:
        return False
    # Recorded first: the owed test launch's worker would drop WORKER_CONV.
    r.set(DIRECTOR_CONVERSATION_ID=conv)
    if not _owed_launch_first(driver_):
        return True  # where the run is leads here again
    try:
        built = Path(run_director.build_job_spec(driver_.state(), "send", job, text))
    except common.Done as d:
        _error(driver_, d.line)
    spec = built.with_name(f"{built.stem}-resumed.txt")
    common.write_atomic(spec, RESUMED_SPEC + built.read_text(encoding="utf-8"))
    # LAST_DIRECTOR_SPEC: a retry after a usage limit repeats the resumed spec.
    driver_.state().set(LAST_DIRECTOR_SPEC=str(spec), DIRECTOR_RESUMED=mark)
    director(driver_, "send", spec=str(spec), held=lambda: driver_.state().set(DIRECTOR_RESUMED=None))
    return True


def keep_conversation(driver_):
    """Run as a driver starts, before it starts any worker. A worker that did not settle (paused or killed) left its
    conversation in WORKER_CONV, which the next worker's start drops, and that worker may come before the interrupted
    work: a test launch (rule 2, or the task loop's after a switch of picks) or a waiting message's job (rule 11). So
    the conversation is recorded where it is resumed from: IMPL_CONVERSATION_ID_<id> for the current task's implement or
    fix round (Loop.resume_interrupted), or DIRECTOR_CONVERSATION_ID for the Flight Director that STEP 2 design resumes
    (_resume_director). One started on another pick is not recorded, since switch.py drops that pick's conversation. A
    conversation recorded there already stays. Returns whether it recorded one."""
    r = driver_.state()
    conv, tag = r.get("WORKER_CONV"), str(r.get("WORKER_TAG") or "")
    t = r.get("CURRENT_TASK")
    spec = r.get(f"LAST_IMPL_SPEC_{t}")
    if r.get("STEP") == "2 design" and tag.startswith("director-") and r.get("DIRECTOR_PAIR") == r.get("ROLE_DIRECTOR"):
        key = "DIRECTOR_CONVERSATION_ID"
    elif spec and r.get(f"LOOP_{t}") in ("impl", "fixing") and tag in run_task.round_tags(Path(spec).stem):
        key = f"IMPL_CONVERSATION_ID_{t}"
    else:
        return False
    if not conv or r.get(key):
        return False
    r.set(**{key: conv})
    return True


# -- the design phase

def design_advance(driver_, result_path=None, answer_path=None):
    """One run_design.py call (Design.advance) and the routing of its status."""
    if answer_path is not None and not _owed_launch_first(driver_):
        return
    moved = driver_.state().get("DOCS_MOVED") == "yes"
    # WAITING_ON=director before the call is a job a stopped driver left unfinished: it is sent again first.
    was_open = driver_.state().get("WAITING_ON") == "director"
    code, line, _ = common.call(
        lambda events: run_design.Design(driver_.state_path).advance(result_path, answer_path, moved))
    if moved:
        driver_.state().set(DOCS_MOVED=None)  # after the call: moving the heads again is harmless, missing it is not
    if not was_open:
        # The design loop writes WAITING_ON=director with each new job or consult, before anything has sent it. No
        # Flight Director job is open yet, so message_due must not take that mark for one.
        driver_.state().set(WAITING_ON=None)
    driver_.read_inbox()  # a loop has returned to the driver
    route(driver_, "design", code, line, again=lambda: design_advance(driver_))


def _design_job(driver_, line):
    """DIRECTOR_JOB <job> <input>, from the design loop or the final checks."""
    job = result_words(line)[1]
    # The input is everything after the job name, unchanged: it may be "failed: <file>", or a path with spaces.
    send_job(driver_, job, _after(line, f"DIRECTOR_JOB {job}") or "none")


def _design_consult(driver_, line):
    send_job(driver_, "consult", rest_path(result_words(line), 1))


def _held_for_message(driver_, what):
    """Whether the design loop's next job or consult (what, as the log names it) waits for a message that goes first;
    a wait is logged. Sending nothing is enough: the calls that led here return, rule 11 sends the message, and the
    station run_design has the design loop print the job or consult again."""
    if not message_due(driver_):
        return False
    driver_.state().log(f"a message waits: it goes to the Flight Director before the design loop's {what}")
    return True


def _design_loop_job(driver_, line):
    """The design loop's DIRECTOR_JOB: a message that is due goes first."""
    if not _held_for_message(driver_, result_words(line)[1]):
        _design_job(driver_, line)


def _design_loop_consult(driver_, line):
    """The design loop's CONSULT: a message that is due goes first."""
    if not _held_for_message(driver_, "consult"):
        _design_consult(driver_, line)


def _design_usage(driver_, line):
    pair = result_words(line)[1]
    usage(driver_, f"The test launch of {pair}", _after(line, pair), retry="design")


def station_design(driver_):
    """STEP 2 design, entered when a driver starts and the Flight Director's job had no saved result."""
    if not _resume_director(driver_):
        director_failed(driver_)


def station_design_loop(driver_):
    """STEP run_design ...: the design loop again, which re-prints a pending job or consult."""
    design_advance(driver_)


def rule_saved_result(driver_):
    """A Flight Director result that was saved and not routed (the driver stopped in between), or the retry of a reply
    that was cut off before its result."""
    r = driver_.state()
    saved = str(r.get("LAST_DIRECTOR_RESULT") or "")
    words = result_words(saved)
    if words[:1] == ["RESULT"] and Path(rest_path(words, 1)).is_file():
        # As _director_settled: the conversation has gone on, so no relay of it is open, and director_result
        # settles JOB_RETRIES.
        r.set(LAST_DIRECTOR_RESULT=None, OPEN_RELAY=None, OPEN_USAGE_PROMPT=None, LAST_DIRECTOR_OP=None,
              LAST_DIRECTOR_ARG=None, WAITING_ON=None)
        director_result(driver_, rest_path(words, 1))
        return True
    if words[:1] == ["NOTIFY"] and len(words) > 2:
        r.set(OPEN_RELAY=None)  # as _director_notify
        if not any(item["kind"] == "NOTIFY" and item.get("args") == [words[1]]
                   for item in runbox.outbox_after(driver_.run_dir, 0)):
            driver_.emit("NOTIFY", words[1])
        director(driver_, "notify-ack")
        return True
    arg = r.get("LAST_DIRECTOR_ARG")
    if r.get("LAST_DIRECTOR_OP") == "reply" and arg and Path(arg).is_file():
        # The retry of a reply that met a usage limit, cut off before the Flight Director answered (its driver paused
        # or killed): the relay counts as answered already, so this call is all that still holds the user's answer.
        # Made again here; resumed instead, the job would carry on without it.
        director(driver_, "reply", file=arg)
        return True
    return False


def _repeat_director(driver_, rest):
    r = driver_.state()
    op, arg = r.get("LAST_DIRECTOR_OP"), r.get("LAST_DIRECTOR_ARG") or None
    if not op:
        return  # a switch of the Flight Director pick dropped the call: the step sends its job again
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


def probe(driver_, set_name, one=None, if_changed=False, failed=INTAKE_FAILED, settle=True):
    """One probe.py call (probe.run_advance) and the routing of its status, whose first word it returns: PROBED once
    every pair of the set is probed, FIX_META when the set-up went back to the Flight Director. A failed launch is
    FATAL with the line failed (its {pair} filled in)."""
    driver_.probe_call = {"set": set_name, "one": one, "failed": failed}
    driver_.probing = True  # its workers are the test launch itself, which the owed one never comes before
    try:
        code, line, _ = common.call(
            lambda events: probe_loop.run_advance(common.Run(driver_.state_path), set_name, one, False, if_changed))
    finally:
        driver_.probing = False
    route(driver_, "probe", code, line, settle=settle)
    return _first_word(line)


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


def _repeat_probe(driver_, rest):
    set_name, _, one = rest.partition(" ")
    if set_name == "resume":
        _resume_probe(driver_)  # the same call again, so that this one pays what the run owes
        return
    after_switch = set_name == "step1" and driver_.state().get("SWITCH_PROBE") == "yes"
    probe(driver_, set_name, one or None, failed=SWITCH_FAILED if after_switch else INTAKE_FAILED)


SWITCH_FAILED = ('The test launch of {pair} failed. Say "capcom: switch" to pick again, or "capcom: stop" to end the '
                 'run.')


def _limit_pending(r):
    """Whether a call that a usage limit interrupted is still to be made: waited for, due now, or asked about."""
    return bool(r.get("USAGE_WAIT_UNTIL")) or r.get("LIMIT_RETRY") == "launch" or r.get("DRIVER_PROMPT") == "usage" \
        or r.get("OPEN_USAGE_PROMPT") == "yes"


def _resume_probe_due(r):
    """Whether rule 2 makes the resume set's test launch when it is next tried: the run owes it, and no limited call is
    still to be made."""
    return r.get("RESUME_PROBE_OWED") == "yes" and not _limit_pending(r)


def rule_test_launch(driver_):
    """Rule 2: after switch.py apply (SWITCH_PROBE), test-launch the new picks before any other worker; and after a
    start that read an attach item or adopted a 1.6.0 run (RESUME_PROBE_OWED, which stays until this launch has
    passed, whichever driver makes it), test-launch the resume set when the harness versions changed. An attach read
    while the driver runs owes none: its pairs launch under the versions it started with. The resume set waits while a
    limited call is still to be made: it would start before the retry of that call, and a limit it met would take that
    call's place as the one to retry. After that retry it comes before the next worker: launch_decision holds the
    worker back (PROBE_OWED), the loop call ends there, this rule makes the launch, and the loop runs again from where
    it stopped. Before a call that must not be held back, the launch is made first (_owed_launch_first)."""
    if driver_.state().get("SWITCH_PROBE") == "yes":
        # A failed launch leaves the key set, and so does a usage limit that was waited out: the rule applies again.
        if probe(driver_, "step1", failed=SWITCH_FAILED) == "PROBED":
            driver_.state().set(SWITCH_PROBE=None)
        return True
    if not _resume_probe_due(driver_.state()):
        return False
    # Passed, the run carries on from where it is. Any other return is from a usage limit that was waited out (whose
    # retry pays the debt when it passes): the rules are tried again, since a stop may have ended that wait.
    return _resume_probe(driver_) != "PROBED"


def _resume_probe(driver_):
    """The resume set's test launch, which pays what RESUME_PROBE_OWED records once it passes. It is made with
    --if-changed, and it is part of starting up, so it does not settle a step: a driver killed soon after every start
    must still be caught by its second crash. A usage limit's retry makes it again just so (_repeat_probe). Returns the
    first word of its status."""
    status = probe(driver_, "resume", if_changed=True, settle=False)
    if status == "PROBED":
        driver_.state().set(RESUME_PROBE_OWED=None)
    return status


def _owed_launch_first(driver_):
    """Make the test launch the run owes now, ahead of a call whose worker launch_decision would hold back for it
    (Driver.holds_for_probe). Held back, what the call carries would wait for the next call instead of going on with
    the launch made first: a consult's answer would go back to its question, a notify-ack would wait in
    LAST_DIRECTOR_RESULT, a design-phase job would go to a fallback instead of its conversation, and a set-up job would
    wait for the set-up to come again and send it again. Returns False when the call is not to be made now, and where
    the run is leads to it again: the launch has not passed (a stop ended its wait for a limit), or the retry it needed
    left the stop that follows a limit due."""
    if not driver_.holds_for_probe():
        return True
    _resume_probe(driver_)
    r = driver_.state()
    return r.get("RESUME_PROBE_OWED") != "yes" and r.get("LIMIT_RETRY") != "stop"


def message_due(driver_):
    """Whether rule 11 sends a waiting message now. The design loop's routes ask the same, and must ask just this: a
    job they held back while rule 11 sent nothing would be printed and held back again for ever."""
    r = driver_.state()
    return bool(driver.pending_messages(r)) and not driver_.loop_held and r.get("WAITING_ON") != "director" \
        and r.get("STEP") != "2 design"


def rule_message(driver_):
    """Rule 11: a message the user sent goes to the Flight Director as job user-message once none of its jobs is open
    (WAITING_ON). At STEP 2 design one always is: the design job has led nowhere yet, and sending it again is the
    station's. A message sent first would become the job a fallback resends, over and over. A loop held back for the
    owed test launch runs again first (Driver.loop_held), so the message still waits for the task in progress."""
    if not message_due(driver_):
        return False
    send_job(driver_, "user-message", driver.pending_messages(driver_.state())[0])
    return True


def rule_fallback_first(driver_):
    """Rule 3: a fallback asked for in the design phase is the driver's next action, ahead of an open relay, which is
    the usual reason to ask for one. The fallback takes that relay over: an inbox item answers it (when none does yet),
    so the session no longer sees it as open, and the relay counts as answered (DELIVERED_ANSWER). The fallback's input
    names it (OPEN_RELAY stays), and the fallback reads the user's answer in RELAY_DIR if there is one. A waiting prompt
    is not taken over: the third fallback in a row asks one, which every start would then ask again without ever
    reading the reply. Nor does a fallback start during a usage wait or at a usage prompt: it would run on the same
    sign-in as the limited call and meet the same limit. rule_fallback takes what this rule leaves."""
    if not driver_.fallback_requested:
        return False
    r = driver_.state()
    if not _design(r) or r.get("USAGE_WAIT_UNTIL") or r.get("OPEN_USAGE_PROMPT") == "yes":
        return False
    question = driver_._waiting_question()
    if question is not None:
        if question["kind"] != "RELAY":
            return False
        # reply checks that no inbox item answers the relay, and writes its answer, under this lock. So either its
        # answer comes first, and the fallback reads the file the session wrote in RELAY_DIR before it ran reply, or the
        # item comes first, and a reply after it is queued as a message (autopilot.checked_answer): no answer is lost,
        # and none is sent twice.
        with common._FileLock(driver_.run_dir / runbox.SESSION_LOCK):
            if runbox.answer_for(driver_.run_dir, question["n"]) is None:
                runbox.request(driver_.run_dir, "taken-over", session="driver", answers=question["n"])
        # The item comes before DELIVERED_ANSWER: a driver killed between the two leaves the request, the relay and its
        # item, and the next one finds the item, writes no second, and starts the same fallback.
        r.set(DELIVERED_ANSWER=question["n"])
    director_failed(driver_)
    return True


def rule_fallback(driver_):
    """A fallback item was read: in the design phase a fallback Flight Director starts; otherwise it is skipped."""
    if not driver_.fallback_requested:
        return False
    if not _design(driver_.state()):
        driver_.fallback_requested = False
        driver_.state().log("fallback asked for after plan approval: skipped (there is no conversation to replace)")
        return False
    # The request is done with once the fallback's own call has returned a status other than ERROR (director); a
    # driver killed before that, or a call that ends in an ERROR, leaves it to the next driver.
    director_failed(driver_)
    return True


def station_intake(driver_):
    """STEP 1 probe: test-launch the picks, then start the Flight Director on its first job, kept open."""
    if probe(driver_, "step1") != "PROBED":
        return  # a usage limit that was waited out: the station comes again
    r = driver_.state()
    r.set(STEP="2 design")
    send_job(driver_, r.get("FIRST_JOB") or "start", r.get("FIRST_JOB_INPUT") or "none")


# -- the set-up of execution ("Set up execution" in references/driver.md)

def _manifest(driver_):
    """The flight manifest's KEY=VALUE lines; an unreadable one stops the driver with an error."""
    path = driver_.state().need("FLIGHT_MANIFEST")
    try:
        return common.read_meta(path)
    except (OSError, UnicodeDecodeError) as e:
        driver_.emit("ERROR", driver._one_line(f"FLIGHT_MANIFEST unreadable: {path}: {e}"))
        raise driver.Stop("error") from None


def _baseline_skips(r, values):
    """BASELINE_SKIP (multi-repo: each BASELINE_SKIP_<k>) as the manifest has it, empty when it has none."""
    if not r.is_multi_repo:
        return {"BASELINE_SKIP": values.get("BASELINE_SKIP", "")}
    keys = [f"BASELINE_SKIP_{common.repo_key(name)}" for name in r.repos]
    return {k: values.get(k, "") for k in keys}


def setup(driver_, from_item=1):
    """The eight items of the set-up of execution, from from_item on. A restart enters at item 2; item 4 is skipped
    once the baseline has passed. An item that sends a Flight Director job returns: that job's result goes on with
    the set-up (director_result)."""
    r = driver_.state()
    if from_item <= 1:
        # From now on every Flight Director job starts a fresh worker run.
        r.set(DIRECTOR_CONVERSATION_ID=None, DIRECTOR_KEEP_OPEN=None, PHASE="execution", STEP="3 setup")
    if from_item <= 2:
        values = _manifest(driver_)
        present = {k: values[k] for k in ("FEATURE_BRANCH", "CONVENTION_PATHS", "PR_TARGET") if k in values}
        r.set(**present, **{k: values.get(k, "") for k in ("DESIGN_FILE", "DECISIONS_LOG", "TASKS",
                                                              "GROUND_CREW_PAIR")},
              BASELINE_SKIP=values.get("BASELINE_SKIP", ""), DRIFT_CHECK=values.get("DRIFT_CHECK", "no"))
    if from_item <= 3:
        # A baseline killed mid-run leaves its build output, which init-impl would refuse as a changed worktree.
        left = run_task.gate_leftovers(driver_.state())
        if left:
            driver_.emit("ERROR", driver._one_line(f"baseline leftovers: {left[1]}"))
            raise driver.Stop("error")
        rc, out = common.tool("workspace.py", "init-impl", "--state", str(driver_.state_path))
        if rc != 0:
            driver_.emit("ERROR", driver._one_line(f"init-impl: {out}"))
            raise driver.Stop("error")
    if from_item <= 4 and driver_.state().get("BASELINE_OK") != "yes" and not _baseline(driver_):
        return
    r = driver_.state()
    ids = r.need("TASKS").split()
    if from_item <= 5:
        common.write_atomic(r.run_dir / "queue.txt", " ".join(ids) + "\n")
    if from_item <= 6 and not _validate(driver_, ids):
        return
    if from_item <= 7:
        if probe(driver_, "step3") != "PROBED":
            return
        driver_.state().set(STEP3_PROBED="yes")
    tasks = "1 task" if len(ids) == 1 else f"{len(ids)} tasks"
    driver_.say(f"Plan approved: {tasks}. Implementation is starting.")
    driver_.say(f"Live progress: {r.run_dir}/progress.log (worker logs in {r.run_dir}/logs/).")
    driver_.state().set(STEP="run_task start")


def _gate_log(out):
    """The log gate.py names on its last line (PASSED log=<file> or FAILED <names> log=<file>)."""
    m = re.search(r"\blog=(.*)$", out.splitlines()[-1] if out else "")
    return m.group(1) if m else ""


def _baseline(driver_):
    """Item 4: the check commands on the start commit. True when every one passed; False when a job was sent."""
    r = driver_.state()
    pending = r.get("BASELINE_PENDING")
    if pending:
        # The job for a failure counted already has had no result: held back before its worker started (a usage
        # limit's stop, nobody listening, the owed test launch), or cut off. The same job goes again: the check run
        # again would count the same failure twice. Its result clears the key (_manifest_fixed, _stop_asked).
        send_job(driver_, "baseline-failed", pending)
        return False
    manifest = r.need("FLIGHT_MANIFEST")
    lines = Path(manifest).read_text(encoding="utf-8").splitlines()
    runs = []
    if not r.is_multi_repo:
        base = ["--flight-manifest", manifest, "--worktree", r.need("IMPL_WORKTREE"), "--head",
                r.need("INITIAL_BASE_SHA"), "--log", str(r.run_dir / "gates" / "baseline-{n}.log")]
        skip = ["--skip", r.get("BASELINE_SKIP") or ""]
        runs.append([*base, "--prefix", "VERIFY", *skip])
        if any(line.startswith("GATE_") for line in lines):
            runs.append([*base, *skip])
    else:
        for name in r.repos:
            k = common.repo_key(name)
            if not any(line.startswith(f"VERIFY_{k}_") for line in lines):
                continue
            base = ["--flight-manifest", manifest, "--worktree", r.need(f"IMPL_WT_{k}"), "--head",
                    r.need(f"INITIAL_BASE_SHA_{k}"), "--log", str(r.run_dir / "gates" / f"baseline-{k}-{{n}}.log")]
            skip = ["--repo", k, "--skip", r.get(f"BASELINE_SKIP_{k}") or ""]
            runs.append([*base, "--prefix", "VERIFY", *skip])
            if any(line.startswith(f"GATE_{k}_") for line in lines):
                runs.append([*base, *skip])
    failed_log = None
    for args in runs:
        rc, out = run_task.run_gate(r, *args)  # cleans up after a baseline killed mid-run first
        r.log(f"baseline exit={rc} {_gate_log(out)}")
        if rc not in (0, 1):  # 2 (the worktree) or 64 (bad usage): show the output and stop
            driver_.emit("ERROR", driver._one_line(f"baseline: {out}"))
            raise driver.Stop("error")
        if rc == 1:
            failed_log = _gate_log(out)
    if failed_log is None:
        r.set(BASELINE_OK="yes")
        return True
    fails = driver._number(r.get("BASELINE_FAILS")) + 1
    if fails >= 3:
        r.set(BASELINE_FAILS=fails)
        driver_.emit("ERROR", f"baseline failed three times: {failed_log}")
        raise driver.Stop("error")
    # Counted and recorded as pending in one write, before the job is sent: a driver that comes back to the item
    # before the job's result sends it again (above).
    r.set(BASELINE_FAILS=fails, BASELINE_PENDING=failed_log)
    send_job(driver_, "baseline-failed", failed_log)
    return False


def _validate(driver_, ids):
    """Item 6: validate the task files and GROUND_CREW_PAIR. True when both pass; False when a job was sent."""
    r = driver_.state()
    pending = r.get("META_PENDING")
    if pending:
        # A fix-meta job for a failure counted already (here or at item 7) has had no result: sent again, as the
        # baseline's is (_baseline). Its result clears the key (_meta_fixed, _stop_asked).
        send_job(driver_, "fix-meta", pending)
        return False
    out = common.next_free(r.run_dir, "validate-{n}.txt")
    rc1, o1 = common.tool("validate_meta.py", "tasks", "--state", str(r.path), "--tasks-dir", str(r.docs / "tasks"),
                          "--ids", " ".join(ids), "--design", r.need("DESIGN_FILE"))
    rc2, o2 = common.tool("validate_meta.py", "harness-pair", "--state", str(r.path), "--pair",
                          r.get("GROUND_CREW_PAIR") or "")
    out.write_text(f"{o1}\n{o2}\n", encoding="utf-8")
    if rc1 == 0 and rc2 == 0:
        r.set(META_FAILS=0)
        return True
    _meta_failed(driver_, out)
    return False


def _meta_failed(driver_, file):
    """The plan failed its validation (item 6), or a pair it names failed its test launch (item 7)."""
    r = driver_.state()
    fails = driver._number(r.get("META_FAILS")) + 1
    if fails >= 3:
        r.set(STEP="3 setup", META_FAILS=fails)
        driver_.emit("ERROR", f"the plan failed validation three times: {file}")
        raise driver.Stop("error")
    # Pending until the job's result, as the baseline's failure is (_baseline).
    r.set(STEP="3 setup", META_FAILS=fails, META_PENDING=str(file))
    send_job(driver_, "fix-meta", str(file))


def _plan_approved(driver_, saved, words):
    driver_.state().set(FLIGHT_MANIFEST=rest_path(words, 2))
    setup(driver_, 1)


def _manifest_fixed(driver_, saved, words):
    driver_.state().set(BASELINE_PENDING=None, **_baseline_skips(driver_.state(), _manifest(driver_)))
    setup(driver_, 4)


def _meta_fixed(driver_, saved, words):
    driver_.state().set(META_PENDING=None, GROUND_CREW_PAIR=_manifest(driver_).get("GROUND_CREW_PAIR", ""))
    setup(driver_, 6)


def _stop_asked(driver_, saved, words):
    driver_.state().set(BASELINE_PENDING=None, META_PENDING=None)
    driver_.stop_requested = True


def station_setup(driver_):
    """STEP 3 setup: a driver that starts in the set-up enters it again at item 2."""
    setup(driver_, 2)


# -- the task loop and the final checks ("The task loop" and "The final checks" in references/driver.md)

def _loop_call(driver_, source, advance, again):
    """One call of the task loop or the final checks, advance(events, moved), and the routing of its status. Each task
    the call merged is said and logged before the status is routed, also when the call ends without one because the
    driver stops before a worker starts."""
    moved = driver_.state().get("DOCS_MOVED") == "yes"
    printed = []

    def body(events):
        nonlocal printed
        printed = events
        return advance(events, moved)

    try:
        code, line, _ = common.call(body)
    finally:
        _say_merged(driver_, printed)
    if moved:
        driver_.state().set(DOCS_MOVED=None)  # after the call, as design_advance does
    driver_.read_inbox()  # a loop has returned to the driver
    route(driver_, source, code, line, again=again)


def _say_merged(driver_, events):
    """Each MERGED <id> <head> a loop call printed: said to the user, and a line of the mission log."""
    for event in events:
        words = event.split()
        if words[:1] == ["MERGED"] and len(words) == 3:
            text = f"Merged task {words[1]} at {words[2]}."
            driver_.say(text)
            driver_.state().log(text)


def task_advance(driver_, director_result=None, reply_word=None, answer_path=None):
    """One run_task.py call (Loop.advance) and the routing of its status."""
    # An answer whose worker is held back at its launch (common.Halt, or ERROR NOT_PROBED for a pair with no launch
    # style, as a run adopted from 1.6.0 could have) stays with its question, and the call made again gives it.
    if answer_path is not None and not _owed_launch_first(driver_):
        return

    def advance(events, moved):
        loop = run_task.Loop(driver_.state_path)
        loop.events = events
        return loop.advance(director_result, reply_word, answer_path, moved)

    # A call made again after ERROR NOT_PROBED takes none of these: a loop comes to a worker only after it has used
    # what it was given, and it resumes from its phase.
    _loop_call(driver_, "task", advance, again=lambda: task_advance(driver_))


def finish_advance(driver_, director_result=None, reply_word=None, answer_path=None):
    """One run_finish.py call (Finish.advance) and the routing of its status."""
    if answer_path is not None and not _owed_launch_first(driver_):
        return

    def advance(events, moved):
        return run_finish.Finish(driver_.state_path).advance(director_result, reply_word, answer_path, moved)

    _loop_call(driver_, "finish", advance, again=lambda: finish_advance(driver_))


def _comes_first(driver_):
    """Whether, as a step ends, the driver has something to do before the next: a stop that was asked for, or a message
    for the Flight Director. It goes back to where the run is, which does that and comes back to the step."""
    return driver_.stop_requested or bool(driver.pending_messages(driver_.state()))


def _queue_empty(driver_, line):
    # The final checks come next, after the plan's tasks and again after a final-fix task's (PHASE finish).
    if not _comes_first(driver_):
        driver_.then(finish_advance)


def _escalate(driver_, line):
    send_job(driver_, "escalate", _after(line, "ESCALATE"))


def _fix_meta(driver_, line):
    send_job(driver_, "fix-meta", _after(line, "FIX_META"))


def _loop_consult(driver_, line):
    send_job(driver_, "consult", _after(line, "CONSULT"))


def _yielded(driver_, line):
    # Back to where the run is, whose rule 11 sends the message. The loop yields only before it starts a task, so no job
    # it asked for is open: a WAITING_ON left by a job that was cut off must not keep the message waiting, and the loop
    # yielding, forever.
    driver_.state().set(WAITING_ON=None)


def _prompt_parts(line):
    """(file, words) of a loop's PROMPT <file> <word>... line. The loops print the file unquoted, so a path with a
    space is told apart from the words by the file that is there."""
    rest = _after(line, "PROMPT")
    for end in range(len(rest) - 1, 0, -1):
        if rest[end] == " " and Path(rest[:end]).is_file():
            return rest[:end], rest[end:].split()
    path, _, words = rest.partition(" ")
    return path, words.split()


def _usage_parts(path):
    """(who, detail) from the first line of a loop's usage-limit prompt (common.usage_prompt), which reads
    "<who> hit its model's usage limit: <detail>": cut before that phrase, which the driver's own prompt repeats."""
    try:
        first = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[0]
    except (OSError, IndexError):
        return "A worker", ""
    who, _, detail = first.partition(" hit its model's usage limit")
    return who, detail.removeprefix(": ")


def _loop_prompt(source):
    """The route of a loop's PROMPT. Its usage-limit prompt is asked as the driver's own, whose replies go to the
    loop's, which stays open in the loop's state; every other prompt is shown as the loop wrote it."""
    def shown(driver_, line):
        path, words = _prompt_parts(line)
        if words == common.USAGE_REPLIES:
            who, detail = _usage_parts(path)
            # A run 1.6.0 stopped at this prompt recorded no USAGE_DETAIL: the prompt's own text has it.
            usage(driver_, who, driver_.state().get("USAGE_DETAIL") or detail, retry=source)
            return
        driver_.emit("PROMPT", path, *words)
        raise driver.Stop("needs-user")

    return shown


PAUSED = 'Paused. Say "capcom: switch" to change the picks, or "continue my mission run for {topic}" to carry on.'


def _say_paused(driver_):
    """The user replied "pause" to a prompt: the words CAPCOM says for "capcom: pause". The driver then stops as
    paused, which wait reports as IDLE, on which the session says nothing, so this note is all the user is told."""
    driver_.say(PAUSED.format(topic=driver_.state().get("TOPIC", "")))


def _paused(driver_, line):
    _say_paused(driver_)
    raise driver.Stop("paused")


def _switch_asked(driver_, line):
    driver_.emit("SWITCH")
    raise driver.Stop("needs-user")


def _loop_stop(driver_, line):
    driver_.stop_requested = True  # dispatch nothing more: the report station is next


def station_task_loop(driver_):
    """STEP run_task ...: the task loop, which carries on from its phase."""
    task_advance(driver_)


def _verified(driver_, line):
    driver_.state().set(STEP="5 4", VERIFY_LOG=_after(line, "VERIFIED"))
    if not _comes_first(driver_):
        landing(driver_)


def _run_queue(driver_, line):
    driver_.then(task_advance)  # queue.txt holds the final fix alone


def station_finish_loop(driver_):
    """STEP run_finish ...: the final checks, which carry on from their phase. A final fix they queued that is not
    built yet is built first: they set STEP back to run_finish as they queue it, and a new final review without it
    would be wrong."""
    r = driver_.state()
    queue = r.run_dir / "queue.txt"
    if r.get("FIN_PHASE") == "review" and queue.is_file() and queue.read_text(encoding="utf-8").split():
        task_advance(driver_)
    else:
        finish_advance(driver_)


# -- landing and the report ("Landing" and "The report" in references/driver.md)

# Item 4's fixed text, with the targets that moved.
BASE_MOVED = ('{targets} moved while this run worked. Reply "continue" to land the branch as it is (a PR will show any '
              'conflicts), or "keep" to keep the branch without landing it.')


def landing(driver_, from_item=4):
    """Items 4 to 6 from from_item on, then the report. Item 4 ends with the LANDING the session lands the branch for,
    or with the pr job whose result leads there; the session's answer carries on at item 5. A driver that comes back to
    an item does it again, and each is safe to repeat."""
    if from_item <= 4:
        answer = _landed_answer(driver_)
        if answer is None:
            _offer_landing(driver_)
        else:
            _landed(driver_, answer)  # answered already: a driver stopped before it acted on the answer
        return
    if from_item <= 5 and _close_jira(driver_):
        return  # the jira-close job's result carries on with item 6
    _clean_up(driver_)


def _landing_repos(r):
    """The repos to land: in a multi-repo run each one a task was merged into; else None, for the one repo."""
    return r.touched_repos() if r.is_multi_repo else [None]


def _repo_value(r, key, repo):
    """The state's <key>, or <key>_<k> for a repo of a multi-repo run."""
    return r.get(f"{key}_{common.repo_key(repo)}" if repo else key)


def _verify_log(r):
    # A run 1.6.0 stopped in landing recorded the log only where the final checks kept it.
    return r.get("VERIFY_LOG") or r.get("FIN_VERIFY_LOG") or ""


def _offer_landing(driver_):
    """Item 4: check that no target moved, have the Flight Director write the PR's text unless no repo can open one,
    and hand the landing to the session."""
    driver_.state().set(STEP="5 4")
    _check_base(driver_)
    r = driver_.state()
    if all(_repo_value(r, "START_HOW", repo) == "no-remote" and r.get("REQUIREMENTS_SOURCE") == "written"
           for repo in _landing_repos(r)):
        _emit_landing(driver_)
    send_job(driver_, "pr", _verify_log(r))


def _check_base(driver_):
    """Item 4's first check, once per run: did a target move while the run worked? Asks (and stops) when one did."""
    r = driver_.state()
    if r.get("BASE_DRIFT_OK") == "yes":
        return
    ahead, targets, current = [], [], True
    for repo in _landing_repos(r):
        target = _repo_value(r, "PR_TARGET", repo) or ""
        rc, out = common.tool("base-drift.sh", r.repo_checkout(repo), target, r.repo_feature_branch(repo))
        if rc == 1:
            ahead.append(f"{repo}:\n{out}" if repo else out)
            targets.append(f"`{target}`")
        elif rc == 64:  # shown, and landing goes on
            driver_.say(driver._one_line(out))
            current = False
        elif rc != 0:
            driver_.emit("ERROR", driver._one_line(f"base-drift: {out}"))
            raise driver.Stop("error")
    if ahead:
        r.set(WAITING_ON="user")
        text = "\n\n".join(ahead) + "\n\n" + BASE_MOVED.format(targets=", ".join(dict.fromkeys(targets)))
        driver_.ask("base-drift", text, ["continue", "keep"])
    if current:
        r.set(BASE_DRIFT_OK="yes")


def _base_moved_answered(driver_, word):
    if word == "continue":
        driver_.state().set(BASE_DRIFT_OK="yes")
        landing(driver_)
    elif word == "keep":
        driver_.state().log("landing: the target moved, and the user kept the feature branch without landing it")
        landing(driver_, 6)
    else:
        driver_._unrouted(f"prompt base-drift {word}")


def _emit_landing(driver_, pr_ready=None):
    """Hand the landing to the session: <RUN_DIR>/landing.txt holds what it needs. pr_ready: the words after PR_READY,
    when the pr job ran."""
    r = driver_.state()
    values = {"VERIFY_LOG": _verify_log(r), "MODE": "no-remote" if pr_ready is None else "pr",
              "PUSH_NOW": "yes" if r.get("REQUIREMENTS_SOURCE") == "jira" else "no"}
    if pr_ready is not None:
        values["PR_READY"] = " ".join(quote_path(w) for w in pr_ready)
    path = r.run_dir / "landing.txt"
    common.write_atomic(path, "".join(f"{k}={v}\n" for k, v in values.items()))
    r.set(WAITING_ON="user")
    driver_.emit("LANDING", str(path))
    raise driver.Stop("needs-user")


def _landed_answer(driver_):
    """The session's answer to the newest LANDING (its results), or None while there is none."""
    asked = next((i for i in reversed(runbox.outbox_after(driver_.run_dir, 0)) if i["kind"] == "LANDING"), None)
    answer = None if asked is None else runbox.answer_for(driver_.run_dir, asked["n"])
    return None if answer is None else answer.get("args") or []


def _landing_results(r, answer):
    """(repo, result) for each result of the session's answer: pr=<url>, merged-local or kept, after <repo>: in a
    multi-repo run (autopilot.py reply checks the form)."""
    return [tuple(a.partition(":")[::2]) if r.is_multi_repo else (None, a) for a in answer]


def _pr_urls(results):
    return [result.removeprefix("pr=") for _, result in results if result.startswith("pr=")]


def _landed(driver_, answer):
    """The session has landed the branch: the mission log says how, which the report reads; then item 5 on."""
    r = driver_.state()
    for repo, result in _landing_results(r, answer):
        prefix = f"{repo}: " if repo else ""
        if result.startswith("pr="):
            r.log(f"PR {result.removeprefix('pr=')}")
        elif result == "merged-local":
            r.log(f"landing: {prefix}merged locally into {_repo_value(r, 'PR_TARGET', repo)}")
        else:
            r.log(f"landing: {prefix}kept as the feature branch {r.repo_feature_branch(repo)}")
    landing(driver_, 5)


def _close_jira(driver_):
    """Item 5: a JIRA run with a PR sends jira-close, and its result goes on with item 6. True when it was sent."""
    r = driver_.state()
    r.set(STEP="5 5")
    if r.get("REQUIREMENTS_SOURCE") != "jira":
        return False
    answer = _landed_answer(driver_)
    if answer is not None:
        urls = _pr_urls(_landing_results(r, answer))
    elif r.get("LAST_JOB") == "jira-close":
        urls = str(r.get("LAST_JOB_INPUT") or "").split()  # a run 1.6.0 stopped here, with no answer on record
    else:
        urls = []
    if not urls:
        return False
    send_job(driver_, "jira-close", " ".join(urls))
    return True


def _jira_done(driver_, saved):
    # The line as it was written: what was done to the issue is prose, which result_words would cut short.
    driver_.state().log(common.first_nonempty_line(Path(saved).read_text(encoding="utf-8")))
    landing(driver_, 6)


def _clean_up(driver_):
    """Item 6: remove the implementation worktree(s), then delete each feature branch the session merged locally."""
    driver_.state().set(STEP="5 6")
    rc, out = common.tool("workspace.py", "remove-impl", "--state", str(driver_.state_path))
    if rc != 0:
        driver_.say(driver._one_line(f"remove-impl: {out}"))
    else:
        r = driver_.state()
        for repo, result in _landing_results(r, _landed_answer(driver_) or []):
            if result == "merged-local":
                _delete_branch(driver_, r.repo_checkout(repo), r.repo_feature_branch(repo))
    driver_.state().set(STEP="5 7")
    driver_.read_inbox()  # what came while the landing ran goes to the Flight Director before it writes the report
    if not _comes_first(driver_):
        report(driver_)


def _delete_branch(driver_, checkout, branch):
    if common.git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is None:
        return  # deleted already, by a driver that came to this item before
    res = common.run(["git", "-C", checkout, "branch", "-d", branch])
    if res.returncode != 0:
        driver_.say(driver._one_line(f"git branch -d {branch}: {(res.stdout + res.stderr).strip()}"))


def report(driver_):
    """Item 7, and the station a stop goes to: the cost summary, then the Flight Director's closing report."""
    if any(i["kind"] == "DONE" for i in runbox.outbox_after(driver_.run_dir, 0)):
        _run_over(driver_)  # shown already: a driver stopped before it recorded the run as done
    r = driver_.state()
    r.set(STEP="5 7")
    costs = r.run_dir / "costs.md"
    rc, out = common.tool("costs.py", "--state", str(driver_.state_path), "--out", str(costs))
    if rc != 0:
        driver_.say(driver._one_line(f"costs.py: {out}"))
    send_job(driver_, "report", f"{r.run_dir / 'mission-log.md'} {costs}")


def _reported(driver_, words):
    driver_.emit("DONE", rest_path(words, 2))
    _run_over(driver_)


def _run_over(driver_):
    driver_.state().set(PHASE="done", WAITING_ON="")
    raise driver.Stop("done")


def station_landing(driver_):
    """STEP 5 <item>: landing from that item on; 5 7 is the report."""
    step = str(driver_.state().get("STEP") or "")
    item = step.partition(" ")[2]
    if item == "7":
        report(driver_)
    elif item in ("4", "5", "6"):
        landing(driver_, int(item))
    else:
        driver_._unrouted(f"state STEP={step}")


# -- usage limits

AUTO_RETRIES = 3  # the times in a row the driver retries a limited step by itself before it asks
USAGE_WAITING = ('Usage limit on {pair}. The run waits until {at} and then finishes the interrupted step. Say '
                 '"capcom: switch" to change the picks instead.')


def _usage_reset(r):
    """USAGE_RESET, epoch seconds, or None when it is empty or names no time."""
    value = str(r.get("USAGE_RESET") or "")
    if not value.isdigit():
        return None
    try:
        time.localtime(int(value))
    except (ValueError, OverflowError, OSError):
        return None
    return int(value)


def _usage_step(r):
    """The step a limit's retries are counted against: USAGE_STEP, a worker's label, without the number at its end
    and without the -resume or -resumed a resumed worker's label ends in (run_task.round_tags, _resume_director). A
    reviewer's label is its spec file's name, which gets the next free number each time the review is started; and a
    round's limits, resumed or not, are one step's, else each would start the automatic retries again."""
    return re.sub(r"(-[0-9]+)?(-resumed?)?$", "", str(r.get("USAGE_STEP") or ""))


def _wait_until(r, reset, retry):
    """Record a wait for this reset time, which ends USAGE_RESET_MARGIN seconds after it; returns that end."""
    until = reset + runbox.setting("USAGE_RESET_MARGIN", r.s)
    r.set(USAGE_WAIT_UNTIL=until, USAGE_RETRY_CALL=retry, OPEN_USAGE_PROMPT=None)
    return until


def usage(driver_, who, detail, retry):
    """A usage limit stopped a call; retry names the call to make again. Every limit comes here. When its reset time
    is known and near enough, and the step has not been retried AUTO_RETRIES times in a row, the driver waits for it
    and makes the call again; otherwise it asks the user. The note and the progress line about a wait name its end,
    USAGE_WAIT_UNTIL, as wait and status do; a wait already over is neither said nor logged, and the call is made again
    at once.

    It returns once the retry has been made, or when a stop was asked for during the wait. A caller must not take the
    limited call to have led anywhere after that."""
    r = driver_.state()
    reset = _usage_reset(r)
    step = _usage_step(r)
    if step != str(r.get("USAGE_LAST_STEP") or ""):
        r.set(USAGE_AUTO_RETRIES=0, USAGE_LAST_STEP=step)
    if reset is not None and reset - driver_.clock() <= runbox.setting("USAGE_WAIT_MAX", r.s) \
            and driver._number(r.get("USAGE_AUTO_RETRIES")) < AUTO_RETRIES:
        # Recorded before it is said: a driver killed in between resumes the wait without saying it again.
        until = _wait_until(r, reset, retry)
        if until > driver_.clock():
            pair, at = r.get("USAGE_PAIR", ""), time.strftime("%H:%M", time.localtime(until))
            driver_.say(USAGE_WAITING.format(pair=pair, at=at))
            r.log(f"usage limit on {pair}: waiting until {at}, then retrying")
        driver_.wait_out()
        return
    r.set(USAGE_RETRY_CALL=retry)
    text, words = common.usage_prompt(who, detail), list(common.USAGE_REPLIES)
    if reset is not None:
        text += (f"\nThe limit resets at {time.strftime('%Y-%m-%d %H:%M', time.localtime(reset))}. "
                 'Reply "wait" to wait until then and retry.')
        words.insert(1, "wait")
    driver_.ask("usage", text, words)


def _usage_answered(driver_, word):
    """The reply to the driver's usage-limit prompt."""
    r = driver_.state()
    retry = str(r.get("USAGE_RETRY_CALL") or "")
    if word == "retry":
        r.set(USAGE_AUTO_RETRIES=0)
        driver_.retry_asked = True  # the retry's worker comes first: no owed test launch before it (launch_decision)
        repeat_call(driver_, retry)
    elif word == "wait":
        reset = _usage_reset(r)
        r.set(USAGE_AUTO_RETRIES=0)
        _wait_until(r, int(driver_.clock()) if reset is None else reset, retry)
        driver_.wait_out()
    elif retry in ("task", "finish"):
        # The loop's own prompt is still open: switch, pause and stop are its replies too, and it acts on them.
        (task_advance if retry == "task" else finish_advance)(driver_, reply_word=word)
    elif word == "stop":
        driver_.stop_requested = True
    elif word in ("switch", "pause"):
        if retry == "director":
            # Nothing was done: the call stays to be asked about again (rule 6), unless a switch of the Flight
            # Director pick drops it. A test launch or the design loop is made again by its step.
            driver_.state().set(OPEN_USAGE_PROMPT="yes")
        if word == "switch":
            _switch_asked(driver_, word)
        _say_paused(driver_)
        raise driver.Stop("paused")
    else:
        driver_._unrouted(f"prompt usage {word}")


def rule_old_usage_prompt(driver_):
    """Rule 6: the Flight Director's usage-limit prompt a 1.6.0 session was paused at (OPEN_USAGE_PROMPT). It recorded
    the call in LAST_DIRECTOR_OP and LAST_DIRECTOR_ARG as the driver does, so the prompt is asked again, and retry
    makes that call. The driver keeps the key too when a switch or a pause leaves its own prompt unanswered."""
    if driver_.state().get("OPEN_USAGE_PROMPT") != "yes":
        return False
    try:
        usage(driver_, "The Flight Director", "the limit this run was paused on", retry="director")
    except driver.Stop:
        driver_.state().set(OPEN_USAGE_PROMPT=None)  # only once the question is out
        raise
    return True  # waited out (a 1.6.0 run's limit has no reset time, so it is always asked)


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
    ("design", "DIRECTOR_JOB"): _design_loop_job,
    ("design", "CONSULT"): _design_loop_consult,
    ("design", "USAGE_LIMIT"): _design_usage,
    ("design", "ERROR"): _error,
    ("task", "QUEUE_EMPTY"): _queue_empty,
    ("task", "ESCALATE"): _escalate,
    ("task", "FIX_META"): _fix_meta,
    ("task", "CONSULT"): _loop_consult,
    ("task", "YIELD"): _yielded,
    ("task", "PROMPT"): _loop_prompt("task"),
    ("task", "PAUSED"): _paused,
    ("task", "SWITCH"): _switch_asked,
    ("task", "STOP"): _loop_stop,
    ("task", "ERROR"): _error,
    ("finish", "VERIFIED"): _verified,
    ("finish", "DIRECTOR_JOB"): _design_job,
    ("finish", "RUN_QUEUE"): _run_queue,
    ("finish", "CONSULT"): _loop_consult,
    ("finish", "PROMPT"): _loop_prompt("finish"),
    ("finish", "PAUSED"): _paused,
    ("finish", "SWITCH"): _switch_asked,
    ("finish", "STOP"): _loop_stop,
    ("finish", "ERROR"): _error,
})
RETRY_CALLS.update({"director": _repeat_director, "probe": _repeat_probe,
                    "design": lambda driver_, rest: design_advance(driver_),
                    # Handed to Driver.then: a retry is made from inside the loop call that met the limit, and a
                    # long run's retries must not pile up on Python's stack.
                    "task": lambda driver_, rest: driver_.then(task_advance, reply_word="retry"),
                    "finish": lambda driver_, rest: driver_.then(finish_advance, reply_word="retry")})
driver.STATIONS.update({"1": station_intake, "2": station_design, "run_design": station_design_loop,
                        "3": station_setup, "run_task": station_task_loop, "run_finish": station_finish_loop,
                        "5": station_landing, "report": report})
driver.PROMPTS.update({"director-failed": _failed_twice_answered, "usage": _usage_answered,
                       "base-drift": _base_moved_answered, "fallbacks": _fallbacks_answered})
driver.RULES.update({"limit-retry": lambda driver_: repeat_call(driver_, driver_.state().get("USAGE_RETRY_CALL")),
                     "probe-due": lambda driver_: _resume_probe_due(driver_.state()),
                     "keep-conversation": keep_conversation,
                     "test-launch": rule_test_launch, "fallback-first": rule_fallback_first,
                     "old-usage-prompt": rule_old_usage_prompt, "saved-result": rule_saved_result,
                     "fallback": rule_fallback, "message": rule_message})


def _deliver_relay(driver_, question, answer):
    """The user answered a relay: the answer goes to the conversation that asked. OPEN_RELAY stays until that
    conversation has gone on (a result, a notice or its next relay): a fallback for one that never does names it.
    The relay counts as answered (DELIVERED_ANSWER) only once the reply's call has returned (MARKS_DELIVERED): held back
    before the Flight Director's worker starts, or stopped while it runs (a pause, a kill), the reply is sent again by
    the next driver, instead of the job being resumed without it."""
    n = question.get("n")
    driver_.state().set(LAST_DIRECTOR_RESULT=None, WAITING_ON="director")
    director(driver_, "reply", file=(answer.get("args") or [""])[0],
             sent=(lambda: driver_.state().set(DELIVERED_ANSWER=n)) if n else None)


def _deliver_prompt(driver_, question, answer):
    """The user replied to a prompt a loop asked (the driver's own prompts go to PROMPTS): the word goes back to the
    loop STEP names."""
    step = str(driver_.state().get("STEP") or "")
    loop = step.partition(" ")[0]
    if loop not in ("run_task", "run_finish"):
        driver_._unrouted(f"answer PROMPT at STEP={step}")
    (task_advance if loop == "run_task" else finish_advance)(driver_, reply_word=(answer.get("args") or [""])[0])


def _deliver_landing(driver_, question, answer):
    """The session landed the branch, or kept it."""
    _landed(driver_, answer.get("args") or [])


def _deliver_taken_over(driver_, question, answer):
    """The relay's answer is the item this driver wrote when a fallback took the relay over (rule_fallback_first). A
    driver killed after it wrote the item and before it set DELIVERED_ANSWER reaches the question rule with it when the
    next start no longer meets that rule. The Flight Director that asked is gone, so there is nothing to hand on."""
    driver_.state().log("a relay a fallback took over needs no answer")


driver.DELIVERIES.update({("RELAY", "reply-file"): _deliver_relay, ("PROMPT", "reply-word"): _deliver_prompt,
                          ("LANDING", "landed"): _deliver_landing, ("RELAY", "taken-over"): _deliver_taken_over})
driver.MARKS_DELIVERED.add(("RELAY", "reply-file"))
