"""The run folder's records and the settings. It decides nothing about a run: it only reads and writes records.

A library with no command line. Standard library only, and it imports none of the plugin's other modules: common.py
imports it, so the reverse would be a circular import. Every function that takes run_dir accepts a Path or a str.

Status lines (the message of an exception, for the script that catches it to print):
  ERROR BAD_SETTING <name>=<value> (allowed <low>..<high>)   BadSetting: a setting is no integer or out of range
Exit codes: none of its own.
"""
import os

# name: (default, lowest, highest). All are seconds. They are settings and not constants so that the tests, which run
# the driver as a separate process, can use short values.
SETTINGS = {
    "LISTEN_GRACE": (600, 1, 3600),
    "WAIT_HOLD": (6900, 1, 7200),
    "USAGE_WAIT_MAX": (21600, 0, 691200),
    "USAGE_RESET_MARGIN": (60, 0, 600),
    "OVERLOAD_RETRY_SECONDS": (300, 1, 3600),
}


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
