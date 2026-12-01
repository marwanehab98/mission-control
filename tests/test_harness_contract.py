"""Contract test: every adapter in harnesses.ADAPTERS lives in its own module and defines every piece Adapter
requires. A new adapter that lacks one fails with a message that names it."""
import json
import sys
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL / "scripts"))
import harnesses  # noqa: E402
from harness_base import Adapter  # noqa: E402

FIXTURES = SKILL / "tests" / "fixtures" / "harness"
HOME = FIXTURES / "home"


def missing_pieces(cls):
    """Every name in Adapter.REQUIRED that no class before Adapter in cls's MRO defines in its own vars() (this
    works for classmethods, where comparing getattr results does not)."""
    owners = [c for c in cls.__mro__ if c is not Adapter and c is not object]
    return [n for n in Adapter.REQUIRED if not any(n in vars(c) for c in owners)]


def detect_commands(cls):
    """The commands detect runs for an adapter, the way harnesses._prefetch lists them."""
    cmds = [cls.version_cmd, getattr(cls, "models_cmd", None) or (), ("--help",), ("plugin", "list"), ("mcp", "list"),
            cls.auth_cmd or ()]
    return [tuple(c) for c in dict.fromkeys(tuple(c) for c in cmds) if c]


def fixture_problems(cls):
    """Each command detect runs that has no recorded fixture, and a recorded stream that is missing, named."""
    found = []
    for cmd in detect_commands(cls):
        fixture = harnesses.FIXTURE_FILES.get((cls.binary, *cmd))
        if not fixture or not (FIXTURES / fixture).is_file():
            found.append(f"no fixture for the command: {cls.binary} {' '.join(cmd)}")
    if not (FIXTURES / f"{cls.binary}_stream.ndjson").is_file():
        found.append(f"no recorded stream fixture: {cls.binary}_stream.ndjson")
    if not (cls.session_procs or cls.session_env):
        found.append("nothing marks its sessions (session_procs or session_env)")
    if not isinstance(cls.cross_harness_oauth, bool) or not cls.terms_url or not cls.terms_note:
        found.append("its terms are not declared (cross_harness_oauth True or False, terms_url, terms_note)")
    return found


class HarnessContract(unittest.TestCase):
    def test_each_adapter_detects_the_limit_messages_of_its_own_fixture(self):
        for name, cls in harnesses.ADAPTERS.items():
            with self.subTest(adapter=name):
                lines = (FIXTURES / f"{cls.binary}_usage_messages.txt").read_text().splitlines()
                self.assertTrue(lines, f"no usage messages recorded for {name}")
                for line in lines:
                    got = cls.usage_limit(line, 1000.0)
                    self.assertIsNotNone(got, f"{name} does not detect: {line}")
                    self.assertEqual(got.line, line)

    def test_each_adapter_meets_the_contract(self):
        runner = harnesses.fixture_runner(str(FIXTURES))
        for name, cls in harnesses.ADAPTERS.items():
            with self.subTest(adapter=name):
                self.assertEqual(cls.__module__, f"harness_{name}")
                self.assertEqual(missing_pieces(cls), [], f"{name} lacks pieces of the contract")
                self.assertEqual(fixture_problems(cls), [], f"{name} lacks fixtures or session marks")
                a = cls(runner, HOME, {})
                self.assertIsNotNone(a.find(), "find() found nothing on the fixtures")
                self.assertTrue(a.models(), "models() is empty on the fixtures")
                for call in (a.plugins, a.mcp, a.auth_evidence, a.read_sandbox):
                    call()
                for args in (("full",),
                             ("read", ["/tmp/out"], ["/tmp/repo"], "/tmp/repo")):
                    got = cls.permission_args(*args)
                    self.assertTrue(got and all(isinstance(x, str) for x in got), args)
                self.assertEqual(cls.build_exec_cmd("x", "prompt", ["--model", "m"])[:3], ["x", "-p", "prompt"])
                acc, final = {}, None
                for line in (FIXTURES / f"{cls.binary}_stream.ndjson").read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        final = cls.parse_stream_event(json.loads(line), acc)[1] or final
                self.assertIsNotNone(final, "the recorded stream gives no final envelope")
                self.assertTrue(cls.is_envelope(final))

    def test_a_stub_adapter_is_named(self):
        class Stub(Adapter):
            name = binary = "stub"
            models_cmd = ("models",)
        missing = missing_pieces(Stub)
        self.assertIn("models", missing)
        self.assertIn("permission_args", missing)
        problems = fixture_problems(Stub)
        for expect in ("no fixture for the command: stub --version", "no fixture for the command: stub models",
                       "no fixture for the command: stub --help", "no fixture for the command: stub plugin list",
                       "no fixture for the command: stub mcp list", "no recorded stream fixture: stub_stream.ndjson",
                       "nothing marks its sessions (session_procs or session_env)",
                       "its terms are not declared (cross_harness_oauth True or False, terms_url, terms_note)"):
            with self.subTest(expect=expect):
                self.assertIn(expect, problems)

    def test_a_real_adapter_missing_its_session_marks_is_named(self):
        for cls in harnesses.ADAPTERS.values():
            with self.subTest(adapter=cls.name):
                class Bare(cls):
                    session_procs = session_env = ()
                self.assertEqual(fixture_problems(Bare), ["nothing marks its sessions (session_procs or session_env)"])

    def test_a_real_adapter_with_undeclared_terms_is_named(self):
        for cls in harnesses.ADAPTERS.values():
            with self.subTest(adapter=cls.name):
                class Undeclared(cls):
                    cross_harness_oauth = None
                self.assertEqual(fixture_problems(Undeclared),
                                 ["its terms are not declared (cross_harness_oauth True or False, terms_url, terms_note)"])


if __name__ == "__main__":
    unittest.main()
