"""Tests for self-contained multi-skill Antigravity plugin packaging."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

EXPECTED_SKILLS = {
    "mission",
    "launch-plan",
    "mission-brief",
    "flight-plan",
    "red-green",
    "gatecheck",
    "touchdown",
    "wind-tunnel",
    "flight-readiness",
    "cross-check",
    "spec-drift",
}

EXPECTED_AGENTS = {
    "codebase_details.md",
    "comprehension.md",
    "design_critic.md",
    "implementation_readiness.md",
    "inventive_catalyst.md",
    "structural.md",
    "style.md",
    "synthesizer.md",
    "zoom_out.md",
}

EXPECTED_STANDARDS = {
    "feature-spec-standard.md",
    "heilmeier-standard.md",
    "implementation-readiness-standard.md",
    "re-implementation-standard.md",
    "zoom-out-standard.md",
}

FORBIDDEN_REFS = re.compile(
    r"(superpowers:|/egm-draft\b|/egm-resolve\b|docs/codex\.md|docs/claude\.md|docs/harnesses\.md|CLAUDE_PLUGIN_ROOT|visual-companion\.md)"
)


def frontmatter_value(front, key):
    """The value of a top-level key in a SKILL.md front matter, as one line: a plain or quoted scalar, or a folded
    or literal block (`>`, `|`, with any chomping mark) whose indented lines are joined with spaces."""
    lines = front.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith(f"{key}:"):
            continue
        value = line[len(key) + 1:].strip()
        if value[:1] in (">", "|"):
            block = []
            for more in lines[i + 1:]:
                if more.strip() and not more.startswith((" ", "\t")):
                    break
                block.append(more.strip())
            value = " ".join(part for part in block if part)
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value
    return ""


class PluginBundleTests(unittest.TestCase):
    def test_manifest_and_notices_exist(self):
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        allowed_keys = {
            "$schema", "name", "displayName", "display_name", "description", "version",
            "disabled", "logo", "suggestedPrompts", "suggested_prompts", "skills",
            "author", "homepage", "repository", "license", "keywords", "extensions",
        }
        self.assertEqual(set(manifest) - allowed_keys, set(), "unrecognized plugin.json keys")
        self.assertEqual(manifest.get("$schema"), "https://antigravity.google/schemas/v1/plugin.json")
        self.assertEqual(manifest["name"], "mission-control")
        self.assertLessEqual(len(manifest["description"]), 160)
        prompts = manifest.get("suggestedPrompts")
        self.assertIsInstance(prompts, list)
        self.assertTrue(1 <= len(prompts) <= 3)
        self.assertTrue(all(isinstance(p, str) and p.strip() for p in prompts))
        self.assertTrue(manifest.get("homepage", "").startswith("https://"))
        self.assertTrue((ROOT / manifest["logo"]).is_file())
        self.assertTrue((ROOT / "THIRD_PARTY_NOTICES.md").is_file())
        self.assertFalse((ROOT / "SKILL.md").exists(), "root SKILL.md should live under skills/mission/")

    def test_claude_plugin_manifest_matches_root_manifest(self):
        root_manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        claude_path = ROOT / ".claude-plugin" / "plugin.json"
        self.assertTrue(claude_path.is_file(), ".claude-plugin/plugin.json missing")
        claude_manifest = json.loads(claude_path.read_text(encoding="utf-8"))
        self.assertEqual(claude_manifest["name"], "mission-control")
        for key in ("version", "description", "license", "repository", "author"):
            self.assertEqual(claude_manifest[key], root_manifest[key], key)

    def test_claude_marketplace_manifest_matches_plugin_manifest(self):
        claude_manifest = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        mp_path = ROOT / ".claude-plugin" / "marketplace.json"
        self.assertTrue(mp_path.is_file(), ".claude-plugin/marketplace.json missing")
        mp = json.loads(mp_path.read_text(encoding="utf-8"))
        self.assertEqual(mp["name"], "mission-control")
        self.assertTrue(mp.get("description"))
        self.assertEqual(mp["owner"]["name"], claude_manifest["author"]["name"])
        self.assertEqual(len(mp["plugins"]), 1)
        entry = mp["plugins"][0]
        self.assertEqual(entry["name"], claude_manifest["name"])
        self.assertEqual(entry["source"], "./")
        self.assertEqual(entry["description"], claude_manifest["description"])
        self.assertNotIn("version", entry, "omit version on entry so plugin.json stays the single source of truth")

    def test_all_expected_skills_and_frontmatter(self):
        skills_dir = ROOT / "skills"
        found = {p.name for p in skills_dir.iterdir() if p.is_dir()}
        self.assertEqual(found, EXPECTED_SKILLS)
        for name in sorted(EXPECTED_SKILLS):
            skill_md = skills_dir / name / "SKILL.md"
            self.assertTrue(skill_md.is_file(), name)
            text = skill_md.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"), name)
            fm = text.split("\n---\n", 1)[0]
            self.assertIn(f"name: {name}", fm)
            self.assertIn("description:", fm)
            self.assertLessEqual(len(text.encode("utf-8")), 24000, f"{name}/SKILL.md exceeds agy 24KB cap")

    def test_skills_stay_within_the_published_size_guidance(self):
        """Anthropic's Agent Skills guidance, on top of agy's 24KB cap above: a name of at most 64 lowercase
        letters, digits and hyphens; a description of 1 to 1024 characters with no XML tags; a SKILL.md body
        under 500 lines, with longer material in files the skill points to."""
        for name in sorted(EXPECTED_SKILLS):
            text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            front, body = text[len("---\n"):].split("\n---\n", 1)
            self.assertRegex(name, r"^[a-z0-9]+(-[a-z0-9]+)*$", name)
            self.assertLessEqual(len(name), 64, name)
            description = frontmatter_value(front, "description")
            self.assertTrue(description, f"{name}: empty description")
            self.assertLessEqual(len(description), 1024, f"{name}: description is {len(description)} characters")
            self.assertIsNone(re.search(r"<[A-Za-z/][^>]*>", description), f"{name}: XML tag in description")
            lines = len(body.splitlines())
            self.assertLess(lines, 500, f"{name}/SKILL.md body is {lines} lines")

    def test_vendored_agents_and_standards_exist(self):
        agents = {p.name for p in (ROOT / "agents").iterdir() if p.is_file()}
        self.assertEqual(agents, EXPECTED_AGENTS)
        standards = {p.name for p in (ROOT / "resources" / "document_standards").iterdir() if p.is_file()}
        self.assertEqual(standards, EXPECTED_STANDARDS)
        self.assertTrue((ROOT / "resources" / "execution_instructions.md").is_file())
        for name in sorted(EXPECTED_AGENTS):
            fm = (ROOT / "agents" / name).read_text(encoding="utf-8").split("\n---\n", 1)[0]
            tools = re.search(r"^tools: \[(.*)\]$", fm, re.M)
            self.assertTrue(tools, f"{name}: no tools allowlist")
            claude_tools = {t for t in tools.group(1).split(", ") if t[0].isupper()}
            self.assertEqual(claude_tools, {"Read", "Grep", "Glob"} | ({"Write"} if name == "synthesizer.md" else set()), name)
            self.assertIn("license:", fm, name)
            self.assertIn("mainAgent: false", fm, name)
            self.assertIn("subagent: true", fm, name)

    def test_no_dangling_external_skill_or_doc_references(self):
        hits = []
        for folder in ("skills", "references", "scripts", "agents", "resources"):
            for p in sorted((ROOT / folder).rglob("*")):
                if not p.is_file() or "__pycache__" in p.parts:
                    continue
                for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                    if FORBIDDEN_REFS.search(line):
                        hits.append(f"{p.relative_to(ROOT)}:{n}: {line.strip()[:120]}")
        self.assertEqual(hits, [], "\n".join(hits))

    def test_split_instruction_files_exist_and_cover_every_job(self):
        refs = ROOT / "references"
        for core, folder in (("capsule-communicator.md", "capcom"), ("flight-director.md", "flight-director")):
            text = (refs / core).read_text(encoding="utf-8")
            named = set(re.findall(rf"`({folder}/[a-z0-9-]+\.md)`", text))
            self.assertTrue(named, core)
            for rel in named:
                self.assertTrue((refs / rel).is_file(), f"{core} names missing {rel}")
            on_disk = {f"{folder}/{f.name}" for f in (refs / folder).glob("*.md")}
            self.assertEqual(on_disk, named, f"{folder}/ files not named in {core}'s table")
        # Every job a template or script sends has a section in some job file.
        jobs_text = "".join(f.read_text(encoding="utf-8") for f in (refs / "flight-director").glob("*.md"))
        for job in ("start", "resume", "prepare-plan", "consult", "escalate", "final-review", "verification-failed",
                    "drift-done", "fix-meta", "pr", "jira-close", "report", "user-message", "baseline-failed",
                    "commit-docs", "lens-done", "preflight-check-done", "safety-done", "safety-limit",
                    "plan-review-done"):
            self.assertIn(f"JOB: {job}", jobs_text, job)

    @unittest.skipUnless(shutil.which("agy"), "agy CLI not installed")
    def test_agy_plugin_validate_strict(self):
        r = subprocess.run(["agy", "plugin", "validate", "--strict", "--json", str(ROOT)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["components"]["skills"], len(EXPECTED_SKILLS))
        self.assertEqual(data["components"]["agents"], len(EXPECTED_AGENTS))
        self.assertEqual(data["findings"], [])

    @unittest.skipUnless(shutil.which("claude"), "claude CLI not installed")
    def test_claude_plugin_validate(self):
        r = subprocess.run(["claude", "plugin", "validate", str(ROOT)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
