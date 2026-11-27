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


class HarnessContract(unittest.TestCase):
    def test_each_adapter_meets_the_contract(self):
        runner = harnesses.fixture_runner(str(FIXTURES))
        for name, cls in harnesses.ADAPTERS.items():
            with self.subTest(adapter=name):
                self.assertEqual(cls.__module__, f"harness_{name}")
                self.assertEqual(missing_pieces(cls), [], f"{name} lacks pieces of the contract")
                for cmd, fixture in harnesses.FIXTURE_FILES.items():
                    if cmd[0] == cls.binary:
                        self.assertTrue((FIXTURES / fixture).is_file(), f"{cmd} has no fixture {fixture}")
                a = cls(runner, HOME, {})
                for call in (a.find, a.models, a.plugins, a.mcp, a.auth_evidence, a.read_sandbox):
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
                self.assertTrue(cls.session_procs or cls.session_env, "nothing marks its sessions")

    def test_a_stub_adapter_is_named(self):
        class Stub(Adapter):
            pass
        missing = missing_pieces(Stub)
        self.assertIn("models", missing)
        self.assertIn("permission_args", missing)


if __name__ == "__main__":
    unittest.main()
