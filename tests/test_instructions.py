"""Tests for the instructions a Capsule Communicator session reads: the one command it runs in the background, what
it does with each line autopilot.py prints, and the fixed lines it says.

Usage:
  python3 -I -m unittest discover -s tests -p "test_instructions.py"
"""
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REFS = ROOT / "references"

# The scripts the driver runs, which no session is told to run.
DRIVER_SCRIPTS = ("run_director.py", "run_design.py", "run_task.py", "run_finish.py", "probe.py", "watch.py",
                  "build_spec.py")
SHORTHAND = re.compile(r"`(DESIGN|TASKLOOP|FINISH|PROBE|WATCH|DIRECTOR)[ `]")
BACKGROUND = re.compile(r"(?i)\bin the background\b")
STATUSES = ("RUNNING", "NOTIFY", "RELAY", "PROMPT", "SWITCH", "LANDING", "DONE", "FATAL", "ERROR", "CRASHED",
            "STOPPED unattended", "STOPPED pending", "STOPPED limit", "IDLE", "WATCHING", "TAKEN_OVER",
            "VERSION_MISMATCH")
# Each message of the design's 6.15 and what its table row has to name.
MESSAGES = (
    ("capcom: status", "AUTOPILOT status"),
    ("capcom: pause", "AUTOPILOT pause"),
    ("capcom: stop", "AUTOPILOT stop"),
    ("capcom: switch", "Switch picks"),
    ("capcom: use the fallback", "AUTOPILOT fallback"),
    ("capcom: continue after limits", "AUTOPILOT after-limit continue"),
    ("capcom: stop after limits", "AUTOPILOT after-limit stop"),
    ("anything else", "I only understand: status, use the fallback, pause, switch, stop, continue after limits, "
                      "stop after limits."),
)
# Fixed lines, character for character as the task's decisions file has them (the backslashes included).
FIXED_LINES = (
    ("capcom/run.md",
     r'The run met a usage limit, finished the interrupted step after the limit reset, and stopped. Say \"continue '
     r'my mission run for <TOPIC>\" to carry on, or \"capcom: switch\" to change the picks first. To have this run '
     r'carry on by itself after a limit, say \"capcom: continue after limits\".'),
    ("capcom/run.md",
     r'This session no longer follows the <TOPIC> run, because it was continued from another session. Say '
     r'\"continue my mission run for <TOPIC>\" to follow it here again.'),
    ("capsule-communicator.md", "After a usage limit, this run will now carry on by itself."),
    ("capsule-communicator.md", "After a usage limit, this run will now stop once the interrupted step is finished."),
)


def instruction_files():
    return [ROOT / "skills" / "mission" / "SKILL.md", ROOT / "skills" / "launch-plan" / "SKILL.md",
            REFS / "capsule-communicator.md", *sorted((REFS / "capcom").glob("*.md"))]


def read(path):
    return path.read_text(encoding="utf-8")


def rows(text):
    """The cells of every table row."""
    return [[c.strip() for c in line.strip().strip("|").split("|")] for line in text.splitlines()
            if line.strip().startswith("|")]


class SessionInstructions(unittest.TestCase):
    def test_one_background_command(self):
        for path in instruction_files():
            text = read(path)
            name = path.relative_to(ROOT).as_posix()
            with self.subTest(file=name):
                self.assertEqual([s for s in DRIVER_SCRIPTS if s in text], [], "names a script the driver runs")
                self.assertEqual([m.group(0) for m in SHORTHAND.finditer(text)], [], "uses a script shorthand")
                other = [line for line in text.splitlines() if BACKGROUND.search(line)
                         and "AUTOPILOT wait" not in line and "autopilot.py wait" not in line]
                self.assertEqual(other, [], "something other than wait in the background")

    def test_every_wait_status_has_a_row(self):
        path = REFS / "capcom" / "run.md"
        self.assertTrue(path.is_file(), "capcom/run.md is missing")
        first = [r[0].lstrip("`") for r in rows(read(path))]
        for status in STATUSES:
            with self.subTest(status=status):
                self.assertTrue(any(re.match(rf"{status}\b", cell) for cell in first), f"no row for {status}")

    def test_the_statuses_cover_every_item_the_driver_writes(self):
        # wait prints an outbox item's kind as its status (a SAY comes as a note), so a kind added to the outbox must
        # get a row too.
        sys.path.insert(0, str(ROOT / "scripts"))
        import runbox
        kinds = {status.split()[0] for status in STATUSES}
        self.assertEqual(sorted(set(runbox.OUTBOX_KINDS) - {"SAY"} - kinds), [])

    def test_every_subcommand_named_exists(self):
        ran = subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "autopilot.py"), "--help"],
                             capture_output=True, text=True, timeout=60)
        listed = set(re.search(r"\{([a-z,\n -]+)\}", ran.stdout).group(1).replace("\n", "").replace(" ", "")
                     .split(","))
        named = {}
        for path in instruction_files():
            for word in re.findall(r"AUTOPILOT ([a-z][a-z-]*)", read(path)):
                named.setdefault(word, path.name)
        self.assertTrue({"start", "wait", "reply", "attach", "pause"} <= set(named), named)
        self.assertEqual({w: f for w, f in named.items() if w not in listed}, {})

    def test_capcom_messages(self):
        table = rows(read(REFS / "capsule-communicator.md"))
        for message, does in MESSAGES:
            with self.subTest(message=message):
                if message == "anything else":
                    found = [r for r in table if r[0].lower() == message]
                else:
                    # "capcom: switch ..." takes the picks it names; every other message is its row's whole text.
                    wanted = rf"`{message}( \.\.\.)?`"
                    found = [r for r in table if re.fullmatch(wanted, r[0])]
                self.assertEqual(len(found), 1, f"rows for {message}")
                self.assertIn(does, found[0][1])

    def test_a_resume_with_a_switch_has_one_ending(self):
        # "Switch picks" attaches, starts, waits and says the "Resumed" line itself for a resume. Were "Resume a run"
        # to take the session back to its own item 3, all four would happen twice.
        switch = read(REFS / "capcom" / "switch.md")
        ending = switch[switch.index("\n6. **"):]
        for part in ('when "Resume a run" sent you here, first run `AUTOPILOT attach`', "`AUTOPILOT start`",
                     "`AUTOPILOT wait`", "Resumed the <TOPIC> run at step <STEP>."):
            with self.subTest(switch_has=part):
                self.assertIn(part, ending)
        resume = read(REFS / "capcom" / "resume.md")
        check = resume[resume.index("\n2. **"):resume.index("\n3. **")]
        hand_offs = [line for line in check.splitlines() if 'run "Switch picks"' in line.replace("Run ", "run ")]
        self.assertEqual(len(hand_offs), 3, "the user asked for other picks, only UNKNOWN lines, and a terms warning "
                                            "answered with pick again")
        for line in hand_offs:
            with self.subTest(hand_off=line.strip()[:60]):
                self.assertIn("Its items 6 and 7 finish the resume: do not come back to this file.", line)
        self.assertNotRegex(check, r"brings you to item 3")

    def test_fixed_lines_are_word_for_word(self):
        for rel, line in FIXED_LINES:
            with self.subTest(file=rel, line=line[:40]):
                path = REFS / rel
                self.assertTrue(path.is_file(), rel)
                self.assertIn(line, read(path))


class Documents(unittest.TestCase):
    def test_cli_facts_records_the_decision(self):
        text = read(REFS / "cli-facts.md")
        for word in ("invoke_subagent", "2026-11-27", "flash_lite"):
            with self.subTest(word=word):
                self.assertIn(word, text)
        self.assertRegex(text, r"(?i)[^.\n]*\brevisit\b[^.\n]*\.")

    def test_new_reference_files_exist(self):
        for rel in ("extending.md", "driver.md", "capcom/run.md", "capcom/landing.md"):
            with self.subTest(file=rel):
                self.assertTrue((REFS / rel).is_file(), rel)
        for rel in ("step-2-design.md", "step-3-setup.md", "step-4-tasks.md", "step-5-finish.md"):
            with self.subTest(removed=rel):
                self.assertFalse((REFS / "capcom" / rel).exists(), rel)

    def test_manifests_say_2_0_1(self):
        for rel in ("plugin.json", ".claude-plugin/plugin.json"):
            with self.subTest(file=rel):
                self.assertEqual(json.loads(read(ROOT / rel))["version"], "2.0.1")


if __name__ == "__main__":
    unittest.main()
