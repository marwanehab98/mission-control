"""The commands that run a mission run's driver.

Usage:
  python3 -I autopilot.py drive --state <RUN_DIR>/state.json [--foreground]

`drive` is the driver itself (driver.py). --foreground changes nothing in the driver: it is what the tests and a
person debugging run. It prints `ERROR RUN_BUSY ...` or `ERROR MISSING_FILE <state>` when it cannot hold the run.
Exit 0 (the driver's end is in driver.json and the outbox), 64 on bad usage.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I drops the script dir from sys.path
import driver  # noqa: E402


def parser():
    ap = argparse.ArgumentParser(prog="autopilot.py")
    sub = ap.add_subparsers(dest="command", required=True)
    drive = sub.add_parser("drive")
    drive.add_argument("--state", required=True)
    drive.add_argument("--foreground", action="store_true")
    return ap


def main(argv=None):
    try:
        ns = parser().parse_args(argv)
    except SystemExit as e:
        return 64 if e.code else 0
    return driver.Driver(ns.state).run()


if __name__ == "__main__":
    sys.exit(main())
