"""No harness name in code under scripts/ outside the adapter modules (design 7.1). What one harness needs lives
in its adapter; everything else asks the adapter. Comments and docstrings may name a harness."""
import ast
import io
import re
import sys
import tokenize
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
NAME = re.compile(r"(?i)antigravity|agy|claude")
ADAPTER_MODULES = {"harness_antigravity.py", "harness_claude.py"}
# Each exception is (file, how to find the statement): ("assign", NAME) is the assignment to that name and
# ("import", MODULE) is the `from MODULE import ...` statement. Whole statements are exempt, nothing else.
EXCEPTIONS = [
    # The registry: its keys and class names are where a harness is named once.
    ("harnesses.py", "assign", "ADAPTERS"),
    # The fixture runner's file names, one per recorded CLI command (a development aid, not a run-time choice).
    ("harnesses.py", "assign", "FIXTURE_FILES"),
    # The two adapter imports that build ADAPTERS.
    ("harnesses.py", "import", "harness_antigravity"),
    ("harnesses.py", "import", "harness_claude"),
    # A state key older runs wrote: still read so a run adopted from an older version keeps its timeout.
    ("common.py", "assign", "LEGACY_TIMEOUT_KEY"),
]


def exempt_lines(path):
    lines = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        for f, kind, what in EXCEPTIONS:
            if f != path.name:
                continue
            if kind == "assign" and isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == what for t in node.targets):
                lines.update(range(node.lineno, node.end_lineno + 1))
            if kind == "import" and isinstance(node, ast.ImportFrom) and node.module == what:
                lines.update(range(node.lineno, node.end_lineno + 1))
    return lines


def hits(source, exempt=frozenset()):
    """file-relative line numbers of NAME/STRING tokens (and f-string text) that name a harness, skipping
    comments, docstrings and the exempt lines."""
    tree = ast.parse(source)
    docs = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docs.update(range(first.lineno, first.end_lineno + 1))
    middle = getattr(tokenize, "FSTRING_MIDDLE", None)
    kinds = {tokenize.NAME, tokenize.STRING} | ({middle} if middle else set())
    found = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type in kinds and NAME.search(tok.string):
            lines = range(tok.start[0], tok.end[0] + 1)
            if not any(n in docs or n in exempt for n in lines):
                found.append(tok.start[0])
    return found


class HarnessNames(unittest.TestCase):
    def test_the_scan_sees_names_and_skips_comments_and_docstrings(self):
        src = '"""claude docs"""\n# claude comment\nx = "claude"\ndef f():\n    """agy"""\n    return antigravity\ny = f"a {1} agy"\n'
        self.assertEqual(hits(src), [3, 6, 7])
        self.assertEqual(hits(src, exempt={3}), [6, 7])

    def test_no_harness_name_in_code_outside_the_adapters(self):
        found = []
        for path in sorted(SCRIPTS.glob("*.py")):
            if path.name in ADAPTER_MODULES:
                continue
            for n in hits(path.read_text(encoding="utf-8"), exempt_lines(path)):
                found.append(f"{path.relative_to(ROOT)}:{n}")
        self.assertEqual(found, [], "a harness name in code; move it behind an attribute of its adapter")


if __name__ == "__main__":
    unittest.main()
