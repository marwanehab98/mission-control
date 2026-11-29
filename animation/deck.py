"""The observation deck of one run: the web player on a port of its own, and the link to it.

Two commands per run (references/capsule-communicator.md, "Observation deck"):
  play.py --link <RUN_DIR>   the Capsule Communicator runs it: it picks the port, saves it in
                             <RUN_DIR>/observation-deck.port and prints the one line to show the user: a Markdown link
                             named "Observation deck" to http://localhost:<port>. With --pill (Antigravity), and while
                             the side pane (pane.py) is up, the link opens that pane instead:
                             sidecar://<plugin>/observation_deck/
  play.py --deck <RUN_DIR>   serves the run's animation on that port until it is stopped; autopilot.py start starts it,
                             detached, never the session
The port is picked before the player starts because nobody reads a background command's output until it ends.
A run resumed while its deck is still up keeps its link: --link prints it again and --deck ends at once. So do all
but one of the decks started for a run at the same moment: the first to save a port wins (claim_port), and a deck
that finds the port taken by this run's deck gives way to it.

The deck closes itself when its run is over (run_over): the run's folder is gone (workspace.py remove-docs or
prune), or the run is done and nobody has looked at the page for DONE_LINGER seconds. So a deck never outlives
its run for long, even where nothing stops a background command when the session that started it ends. A deck that
autopilot.py start starts is detached, so no session ends it: it is given an idle exit as well (play.py
--idle-exit), and closes once no driver holds the run and no page has been open for that long. The next start begins
a new one. Both count from the later of the last look and the moment the deck first saw the run done or its driver
gone, so a deck nobody watched while the run worked still stays up for the link in the message that stopped it."""
import hashlib
import json
import os
import socket
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))  # -I drops script dirs from sys.path
import runbox  # noqa: E402

NAME = "Observation deck"
PORT_FILE = "observation-deck.port"
HOST = "127.0.0.1"  # served to this machine only; the link says localhost
DONE_LINGER = 600   # seconds a finished run's deck stays up after the last look at its page, or after it ended
TAKEN_GRACE = 2.0   # seconds the deck on a port just found taken has to answer: it may not be listening yet
# Players on this machine are asked directly: urlopen would send the request to an HTTP_PROXY, even for 127.0.0.1.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def url(port):
    return f"http://localhost:{port}"


def link_line(port):
    return f"[{NAME}]({url(port)})"


def ident(run_dir):
    """What a deck calls its run when asked (/deck.json): a fingerprint of the run folder, never its path."""
    return hashlib.sha256(str(Path(run_dir).resolve()).encode("utf-8")).hexdigest()[:16]


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def saved_port(run_dir):
    try:
        port = int((Path(run_dir) / PORT_FILE).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def save_port(run_dir, port):
    (Path(run_dir) / PORT_FILE).write_text(f"{port}\n", encoding="ascii")


def claim_port(run_dir, port):
    """Save port for a run that has none saved, and return the run's port. The first to save one wins, so decks started
    at the same moment agree on a port, and all but one of them then find it taken."""
    path = Path(run_dir) / PORT_FILE
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{PORT_FILE}-")
    try:
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(f"{port}\n")
        os.link(tmp, path)  # unlike a rename, a link fails when the name is already taken
        return port
    except FileExistsError:
        saved = saved_port(run_dir)
    finally:
        os.unlink(tmp)
    if saved is None:  # the file names no port
        save_port(run_dir, port)
        return port
    return saved


def serves_this_run(port, run_dir):
    """True when this run's deck is already answering on the port (and not some other program)."""
    try:
        with _DIRECT.open(f"http://{HOST}:{port}/deck.json", timeout=1.0) as r:
            return json.loads(r.read().decode("utf-8")).get("run") == ident(run_dir)
    except (OSError, ValueError):
        return False


def pane_link():
    """The link that opens the side pane, when Antigravity is running it; else None."""
    import pane
    mark = pane.read_mark()
    if not mark:
        return None
    try:
        with _DIRECT.open(f"http://{HOST}:{mark['port']}/deck.json", timeout=1.0) as r:
            up = json.loads(r.read().decode("utf-8")).get("pane") is True
    except (OSError, ValueError):
        up = False
    return f"[{NAME}](sidecar://{mark['sidecar']}/)" if up else None


def link(run_dir, pill=False):
    """Pick (or keep) the run's port and return the line to show the user."""
    port = saved_port(run_dir)
    if port is None or not serves_this_run(port, run_dir):
        port = free_port()
        save_port(run_dir, port)
    return (pane_link() if pill else None) or link_line(port)


def run_over(run_dir, hub, idle_exit=None):
    """True when the deck has nothing left to show anyone: see the module text. idle_exit: the seconds a deck whose run
    no driver holds stays up after the last look at its page; None: no such limit."""
    run_dir = Path(run_dir)
    if not run_dir.is_dir():
        return True
    if hub.viewers > 0:
        return False
    now = time.monotonic()
    # The driver is looked for last, and only once nobody has looked for long enough: looking takes its lock a moment.
    if idle_exit is not None and now - hub.looked > idle_exit:
        if runbox.driver_pid(run_dir) is None:
            hub.free_since = hub.free_since or now
            if now - max(hub.looked, hub.free_since) > idle_exit:
                return True
        else:
            hub.free_since = None
    try:
        done = json.loads((run_dir / "state.json").read_text(encoding="utf-8")).get("PHASE") == "done"
    except (OSError, ValueError, AttributeError):
        return False
    if not done:
        return False
    hub.done_since = hub.done_since or now
    return now - max(hub.looked, hub.done_since) > DONE_LINGER


def taken_by_this_run(port, run_dir):
    """Whether it is this run's deck that holds a port just found taken."""
    deadline = time.monotonic() + TAKEN_GRACE
    while not serves_this_run(port, run_dir):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def serve(run_dir, driver, fps, idle_exit=None):
    """Serve the run's animation on its saved port. 0 when this run's deck is already up, when stopped, and when
    it closed itself because it is over (run_over, which is given idle_exit)."""
    import web
    port = saved_port(run_dir)
    if port is not None and serves_this_run(port, run_dir):
        print(f"{NAME} already open at {url(port)}", flush=True)
        return 0
    if port is None:
        port = claim_port(run_dir, free_port())
    rc = web.serve(driver, HOST, port, fps, name=NAME, shown=url(port), ident=ident(run_dir),
                   over=lambda hub: run_over(run_dir, hub, idle_exit))
    if rc != web.PORT_TAKEN:
        return 0 if rc == 130 else rc
    if taken_by_this_run(port, run_dir):  # a deck of this run started at the same moment
        print(f"{NAME} already open at {url(port)}", flush=True)
        return 0
    port = free_port()          # another program took the port since --link: move, and keep the file true
    save_port(run_dir, port)
    rc = web.serve(driver, HOST, port, fps, name=NAME, shown=url(port), ident=ident(run_dir),
                   over=lambda hub: run_over(run_dir, hub, idle_exit))
    return 0 if rc == 130 else rc
