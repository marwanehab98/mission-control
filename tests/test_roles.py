import contextlib
import copy
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from helpers import removed_after

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "roles.py"
sys.path.insert(0, str(SCRIPT.parent))
import roles as roles_mod  # noqa: E402
import harnesses  # noqa: E402
CATALOG =Path(__file__).resolve().parent / "fixtures" / "catalog.json"
CATALOG_MULTI = Path(__file__).resolve().parent / "fixtures" / "catalog_multi.json"
GOOD = dict(director="antigravity:big@max", safety="antigravity:g@high", crew="antigravity:g@high")


def set_terms(cat):
    """What detect records about each harness's terms, from its adapter, as a catalog made today has it."""
    for name, h in cat["harnesses"].items():
        cls = harnesses.ADAPTERS[name]
        h.update(cross_harness_oauth=cls.cross_harness_oauth, terms={"url": cls.terms_url, "note": cls.terms_note})


class RolesTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(removed_after(self, tempfile.mkdtemp(prefix="roles-")))
        self.catalog = self.d / "catalog.json"
        self.catalog.write_text(CATALOG.read_text())
        self.roles_file = self.d / "cfg" / "roles.json"

    def edit_catalog(self, fn):
        cat = json.loads(CATALOG.read_text())
        fn(cat)
        self.catalog.write_text(json.dumps(cat))

    def roles(self, cmd, *extra, jira="no", **picks):
        picks = {**GOOD, **picks}
        args = {"menu": ["--catalog", str(self.catalog)],
                "check": ["--catalog", str(self.catalog), "--jira", jira] + [x for k, v in picks.items() for x in (f"--{k}", v)],
                "remembered": ["--roles", str(self.roles_file), "--catalog", str(self.catalog)],
                "save": ["--roles", str(self.roles_file)] + [x for k, v in picks.items() for x in (f"--{k}", v)],
                "to-state": ["--roles", str(self.roles_file), "--catalog", str(self.catalog)]}[cmd]
        # The session's harness is named outright: what these tests detect must not depend on where they run.
        r = subprocess.run([sys.executable, "-I", str(SCRIPT), cmd, *args, *extra], capture_output=True, text=True,
                           env={**os.environ, "MISSION_CONTROL_SESSION_HARNESS": "antigravity"})
        return r.returncode, r.stdout.strip()

    def save(self, **picks):
        self.assertEqual(self.roles("save", **picks)[0], 0)

    def test_check_all_ok(self):
        rc, out = self.roles("check")
        self.assertEqual(rc, 0, out)
        self.assertIn("OK session antigravity", out)
        self.assertIn("OK director antigravity:big@max", out)
        self.assertIn("OK crew antigravity:g@high", out)

    def test_check_reports_missing_session_and_role_skills(self):
        self.edit_catalog(lambda c: c["harnesses"]["antigravity"]["skills"].pop("flight-readiness"))
        rc, out = self.roles("check", safety="antigravity:g@high")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING safety antigravity:g@high flight-readiness in antigravity: put it in /home/u/.gemini/config/skills, "
                      "or enable a plugin that has it (agy plugin list)", out)
        self.edit_catalog(lambda c: c["harnesses"]["antigravity"]["skills"].pop("mission"))
        rc, out = self.roles("check")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING session antigravity mission in antigravity:", out)

    def test_missing_without_where_in_an_old_catalog(self):
        def strip(c):
            c["harnesses"]["antigravity"]["skills"].pop("flight-readiness")
            for k in ("skill_dirs", "plugin_cmd", "mcp_cmd"):
                c["harnesses"]["antigravity"].pop(k)
        self.edit_catalog(strip)
        rc, out = self.roles("check")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING safety antigravity:g@high flight-readiness in antigravity\n", out + "\n")

    def test_jira_needs_connected_atlassian(self):
        self.assertEqual(self.roles("check", jira="yes")[0], 0)
        self.edit_catalog(lambda c: c["harnesses"]["antigravity"]["mcp"].update({"atlassian-mcp-server": False}))
        rc, out = self.roles("check", jira="yes")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING director antigravity:big@max atlassian-mcp in antigravity: connect an Atlassian MCP server "
                      "(agy mcp list)", out)
        self.assertEqual(self.roles("check", jira="no")[0], 0)

    def test_unknown_cases(self):
        def broke(c):
            c["harnesses"]["antigravity"]["broken"] = "no models"
        for pick, why in [("zz:g@high", "not detected"), ("antigravity:nope@high", "model nope not detected"),
                          ("antigravity:big@ultra", "effort ultra not detected"), ("junk", "bad pair")]:
            rc, out = self.roles("check", crew=pick)
            self.assertEqual(rc, 1)
            self.assertIn(f"UNKNOWN crew {pick} ", out)
            self.assertIn(why, out)
        self.edit_catalog(broke)
        rc, out = self.roles("check")
        self.assertEqual(rc, 1)
        self.assertIn("UNKNOWN safety antigravity:g@high harness antigravity is broken: no models", out)

    def test_shared_model_note(self):
        rc, out = self.roles("check", director="antigravity:g@xhigh")
        self.assertEqual(rc, 0)
        self.assertIn("NOTE director and crew share antigravity:g; the ladder skips repeated rungs", out)
        self.assertNotIn("NOTE", self.roles("check")[1])

    def assumed_catalog(self):
        cat = json.loads(CATALOG_MULTI.read_text())
        set_terms(cat)
        cat["harnesses"]["claude"].update(auth="oauth", auth_why="assumed: no key")
        cat["harnesses"]["antigravity"].update(auth="oauth", auth_why="saved Google sign-in: token file")
        return cat

    def test_check_notes_an_assumed_sign_in_of_a_harness_that_warned(self):
        # The note sits next to the warning it caused, so the user can see the sign-in was only assumed; accepting
        # the warning keeps it.
        cat = self.assumed_catalog()
        picks = {**GOOD, "crew": "claude:sonnet@high"}
        line = "NOTE claude sign-in was assumed to be OAuth: assumed: no key"
        for accept in ((), ("claude",)):
            lines, bad = roles_mod.check(cat, "no", picks, session_harness="antigravity", accept_tos=accept)
            self.assertEqual(lines.count(line), 1, lines)
            self.assertFalse(bad)
        # A settled sign-in gets no line.
        cat["harnesses"]["claude"]["auth_why"] = "claude auth status: authMethod claude.ai"
        self.assertFalse([x for x in roles_mod.check(cat, "no", picks, session_harness="antigravity")[0]
                          if "sign-in" in x])

    def test_an_assumed_sign_in_that_warned_nothing_gets_no_note(self):
        # Claude's assumed OAuth matters only when another harness's session drives a pick on it: not when it is the
        # session's own harness, and not when no pick uses it.
        cat = self.assumed_catalog()
        on_claude = dict(director="claude:opus@max", safety="claude:sonnet@high", crew="claude:sonnet@high")
        for sess, picks in (("claude", on_claude), ("claude", GOOD), ("antigravity", GOOD)):
            lines, bad = roles_mod.check(cat, "no", picks, session_harness=sess)
            self.assertFalse(bad, lines)
            self.assertFalse([x for x in lines if "sign-in" in x or x.startswith("WARN")], (sess, lines))

    def test_crew_equal_to_director_is_unknown(self):
        rc, out = self.roles("check", director="antigravity:g@high", crew="antigravity:g@high")
        self.assertEqual(rc, 1)
        self.assertIn("UNKNOWN crew antigravity:g@high is the flight director pick, which never implements first; "
                      "pick another effort or model", out)
        self.assertNotIn("OK crew", out)
        self.assertIn("OK director antigravity:g@high", out)

    def test_same_model_other_effort_is_ok_with_note(self):
        rc, out = self.roles("check", director="antigravity:g@xhigh", crew="antigravity:g@medium")
        self.assertEqual(rc, 0)
        self.assertIn("OK crew antigravity:g@medium", out)
        self.assertIn("NOTE director and crew share antigravity:g", out)
        self.assertNotIn("weaker", out)

    def test_director_weaker_than_crew_on_same_model_notes(self):
        rc, out = self.roles("check", director="antigravity:g@medium", crew="antigravity:g@high")
        self.assertEqual(rc, 0)
        self.assertIn("NOTE the ladder's last rung, director antigravity:g@medium, is a lower effort than crew antigravity:g@high "
                      "on the same model, so escalating to it is weaker than the first attempt", out)
        self.assertNotIn("weaker", self.roles("check", director="antigravity:g@xhigh")[1])

    def selections(self):
        return [{k: x[k] for k in GOOD} for x in json.loads(self.roles_file.read_text())["selections"]]

    def remembered(self, *extra):
        rc, out = self.roles("remembered", *extra)
        return rc, [l.split("\t") for l in out.splitlines()]

    A = GOOD
    B = {**GOOD, "crew": "antigravity:small@high"}
    C = {**GOOD, "safety": "antigravity:small@low"}
    D = {**GOOD, "director": "antigravity:big@high"}

    def test_remembered_none_then_a_selection_and_new(self):
        self.assertEqual(self.roles("remembered"), (1, "NONE"))
        self.save()
        rc, rows = self.remembered()
        self.assertEqual(rc, 0)
        self.assertEqual(rows, [
            ["1", "director=antigravity:big@max safety=antigravity:g@high crew=antigravity:g@high", "Selection 1",
             "Flight Director antigravity:big@max, Range Safety antigravity:g@high, Crew antigravity:g@high"],
            ["2", "new", "New", "Pick each role from the menus"]])

    def test_the_last_three_selections_are_kept_newest_first(self):
        for picks in (self.A, self.B, self.C):
            self.save(**picks)
        self.assertEqual(self.selections(), [self.C, self.B, self.A])
        rc, rows = self.remembered()
        self.assertEqual([r[1] for r in rows][-1], "new")
        self.assertEqual(len(rows), 4)  # three selections and "new": one question
        self.assertEqual([r[2] for r in rows], ["Selection 1", "Selection 2", "Selection 3", "New"])
        self.assertIn("crew=antigravity:small@high", rows[1][1])
        # A fourth, new selection drops the least recently used one.
        self.save(**self.D)
        self.assertEqual(self.selections(), [self.D, self.C, self.B])

    def test_saving_a_selection_already_kept_only_moves_it_up(self):
        for picks in (self.A, self.B, self.C):
            self.save(**picks)
        before = {json.dumps(x, sort_keys=True) for x in json.loads(self.roles_file.read_text())["selections"]}
        self.save(**self.A)
        after = json.loads(self.roles_file.read_text())["selections"]
        self.assertEqual(self.selections(), [self.A, self.C, self.B])
        self.assertEqual({json.dumps(x, sort_keys=True) for x in after}, before)  # no entry changed, added or lost
        # So the one used again is no longer the one a new selection drops.
        self.save(**self.D)
        self.assertEqual(self.selections(), [self.D, self.A, self.C])

    def test_a_selection_with_a_pick_the_catalog_lost_is_not_offered_but_stays_saved(self):
        self.save(crew="antigravity:gone@high")
        self.assertEqual(self.roles("remembered"), (1, "NONE"))
        self.save()
        rc, rows = self.remembered()
        self.assertEqual([r[1] for r in rows], [" ".join(f"{k}={v}" for k, v in GOOD.items()), "new"])
        self.assertEqual(len(self.selections()), 2)

    def test_a_picks_file_from_before_selections_is_one_selection(self):
        self.roles_file.parent.mkdir(parents=True)
        self.roles_file.write_text(json.dumps({**GOOD, "saved_at": "2026-11-20T10:00:00+00:00"}))
        rc, rows = self.remembered()
        self.assertEqual((rc, len(rows)), (0, 2))
        self.save(**self.B)
        self.assertEqual(self.selections(), [self.B, GOOD])
        self.assertEqual(json.loads(self.roles_file.read_text())["selections"][1]["saved_at"],
                         "2026-11-20T10:00:00+00:00")

    def test_the_latest_selection_is_also_where_an_older_version_reads_its_picks(self):
        self.save(**self.B)
        self.save()
        top = json.loads(self.roles_file.read_text())
        self.assertEqual({k: top[k] for k in GOOD}, GOOD)  # the file's top level, as before selections were kept
        self.assertEqual(top["saved_at"], top["selections"][0]["saved_at"])
        self.assertEqual(self.selections(), [GOOD, self.B])

    def test_an_unreadable_picks_file_offers_nothing_and_is_replaced_on_save(self):
        self.roles_file.parent.mkdir(parents=True)
        self.roles_file.write_text("{not json")
        self.assertEqual(self.roles("remembered"), (1, "NONE"))
        self.save()
        self.assertEqual(self.selections(), [GOOD])

    @staticmethod
    def on(harness, crew, director=None):
        """A selection with every pick on harness (or the director on another), told apart by the crew effort."""
        return dict(director=f"{director or harness}:big@max", safety=f"{harness}:g@high", crew=f"{harness}:g@{crew}")

    def put(self, *selections):
        for picks in selections:
            roles_mod.save_selection(self.roles_file, picks)

    def read(self):
        return [{k: x[k] for k in GOOD} for x in roles_mod.read_selections(self.roles_file)]

    def test_a_harness_set_is_the_sorted_names_of_the_picks_harnesses(self):
        self.assertEqual(roles_mod.harness_set(self.on("claude", "low")), "claude")
        self.assertEqual(roles_mod.harness_set(self.on("claude", "low", director="antigravity")), "antigravity+claude")
        self.assertEqual(roles_mod.harness_set(self.on("antigravity", "low", director="claude")), "antigravity+claude")

    def test_selections_are_kept_per_harness_set(self):
        claude = [self.on("claude", e) for e in ("low", "medium", "high", "xhigh")]
        agy = [self.on("antigravity", e) for e in ("low", "medium")]
        self.put(*claude, *agy)
        self.assertEqual(self.read(), [agy[1], agy[0], claude[3], claude[2], claude[1]])

    def test_a_mixed_selection_is_its_own_set(self):
        claude = [self.on("claude", e) for e in ("low", "medium", "high")]
        mixed = self.on("antigravity", "low", director="claude")
        self.put(*claude, mixed)
        self.assertEqual(self.read(), [mixed, claude[2], claude[1], claude[0]])

    def test_reusing_a_selection_only_moves_it_up(self):
        a, b, c = (self.on("claude", e) for e in ("low", "medium", "high"))
        x, y = (self.on("antigravity", e) for e in ("low", "medium"))
        self.put(a, b, c, x, y)

        def entries():
            return sorted(json.dumps(e, sort_keys=True) for e in roles_mod.read_selections(self.roles_file))
        before = entries()
        for again, order in ((a, [a, y, x, c, b]),  # across sets
                             (c, [c, a, y, x, b]),  # within its set
                             (c, [c, a, y, x, b])):  # already first
            self.put(again)
            self.assertEqual(self.read(), order)
            self.assertEqual(entries(), before)  # no entry changed, added or lost

    def test_file_gets_version_2_on_save(self):
        self.save()
        data = json.loads(self.roles_file.read_text())
        self.assertEqual(data["version"], 2)
        self.assertEqual(sorted(data), sorted([*GOOD, "version", "saved_at", "selections"]))
        self.assertNotIn("version", data["selections"][0])

    def test_a_file_without_version_is_read_as_before(self):
        entry = lambda picks, day: {**picks, "saved_at": f"2026-11-{day}T10:00:00+00:00"}
        old = [entry(self.B, 22), entry(self.A, 21), entry(self.C, 20)]
        for what, data, want in (("one set of picks", entry(self.A, 20), [self.A]),
                                 ("a list of selections", {**old[0], "selections": old}, [self.B, self.A, self.C])):
            with self.subTest(what):
                self.roles_file.parent.mkdir(parents=True, exist_ok=True)
                self.roles_file.write_text(json.dumps(data))
                self.assertEqual(self.read(), want)
                kept = roles_mod.read_selections(self.roles_file)
                self.put(self.D)
                self.assertEqual(json.loads(self.roles_file.read_text())["version"], 2)
                # The old entries are kept as they were, as far as three of one harness set go.
                self.assertEqual(roles_mod.read_selections(self.roles_file)[1:], kept[:2])

    def test_a_saved_pick_that_is_no_pair_does_not_stop_a_save(self):
        self.roles_file.parent.mkdir(parents=True)
        self.roles_file.write_text(json.dumps({**GOOD, "crew": "junk"}))
        self.put(self.B)
        self.assertEqual(self.read(), [self.B, {**GOOD, "crew": "junk"}])

    def test_a_save_that_dies_before_the_file_is_replaced_keeps_the_old_file(self):
        self.save()
        before = self.roles_file.read_bytes()
        with unittest.mock.patch("os.replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.put(self.B)
        self.assertEqual(self.roles_file.read_bytes(), before)
        self.assertFalse([f.name for f in self.roles_file.parent.iterdir() if f.name.startswith(".roles.json-")])

    def test_a_save_waits_for_another_save_and_keeps_its_selection(self):
        self.save()
        args = [x for k, v in self.B.items() for x in (f"--{k}", v)]
        with (self.roles_file.parent / ".roles.json.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            other = subprocess.Popen([sys.executable, "-I", str(SCRIPT), "save", "--roles", str(self.roles_file), *args])
            self.addCleanup(other.kill)
            with self.assertRaises(subprocess.TimeoutExpired):
                other.wait(timeout=1)
            # What the lock's holder writes meanwhile is what the waiting save then reads.
            self.roles_file.write_text(json.dumps({"selections": [self.C, self.A]}))
        self.assertEqual(other.wait(timeout=30), 0)
        self.assertEqual(self.read(), [self.B, self.C, self.A])

    def test_a_linked_picks_file_stays_a_link(self):
        target = self.d / "dot files" / "roles.json"
        target.parent.mkdir()
        target.write_text(json.dumps(self.A))
        self.roles_file.parent.mkdir(parents=True)
        self.roles_file.symlink_to(target)
        self.put(self.B)
        self.assertTrue(self.roles_file.is_symlink())
        self.assertEqual(json.loads(target.read_text())["crew"], self.B["crew"])

    def test_save_writes_json_and_creates_folder(self):
        self.save()
        data = json.loads(self.roles_file.read_text())["selections"]
        self.assertEqual([{k: x[k] for k in GOOD} for x in data], [GOOD])
        self.assertIn("saved_at", data[0])
        self.assertEqual(self.roles("save", crew="bad")[0], 1)
        self.assertEqual(self.selections(), [GOOD])

    def test_menu_lists_broken_after_numbered(self):
        def broke(c):
            c["harnesses"]["xx"] = {**copy.deepcopy(c["harnesses"]["antigravity"]), "models": [], "broken": "garbled"}
        self.edit_catalog(broke)
        rc, out = self.roles("menu")
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0].split("\t")[:2], ["1", "antigravity"])
        self.assertEqual(lines[1], "BROKEN xx: garbled")

    def test_harness_menu_shows_the_name_in_title_case_and_the_version_as_a_subtitle(self):
        self.catalog.write_text(CATALOG_MULTI.read_text())
        cat = json.loads(CATALOG_MULTI.read_text())
        rc, out = self.roles("menu")
        self.assertEqual(rc, 0)
        self.assertEqual([l.split("\t") for l in out.splitlines()],
                         [["1", "antigravity", "Antigravity", "v" + cat["harnesses"]["antigravity"]["version"]],
                          ["2", "claude", "Claude", "v" + cat["harnesses"]["claude"]["version"]]])
        # Model and effort rows have no subtitle; nor does a harness whose version is unknown.
        self.assertTrue(all(len(l.split("\t")) == 3 for l in self.roles("menu", "--harness", "claude")[1].splitlines()))
        cat["harnesses"]["claude"]["version"] = ""
        self.catalog.write_text(json.dumps(cat))
        self.assertEqual(self.roles("menu")[1].splitlines()[1].split("\t"), ["2", "claude", "Claude"])

    def multi_catalog(self, terms=True, **auth):
        cat = json.loads(CATALOG_MULTI.read_text())
        if terms:
            set_terms(cat)
        for name, how in auth.items():
            cat["harnesses"][name]["auth"] = how
        self.catalog.write_text(json.dumps(cat))

    ON_CLAUDE = dict(director="claude:opus@high", safety="claude:sonnet@high", crew="claude:sonnet@medium")
    CLAUDE_CREW = {**GOOD, "crew": "claude:sonnet@medium"}
    CLAUDE_TERMS = ("Claude consumer terms (section 3) bar scripted access without an API key unless Anthropic "
                    "explicitly permits it, and no permission covers another harness driving Claude Code "
                    "(https://www.anthropic.com/legal/consumer-terms)")

    def test_menu_lists_every_harness_whatever_the_sign_in(self):
        for auth in (dict(antigravity="oauth", claude="oauth"), dict(antigravity="api-key", claude="cloud"), {}):
            self.multi_catalog(**auth)
            for sess in ("antigravity", "claude"):
                rc, out = self.roles("menu", "--session-harness", sess)
                self.assertEqual(rc, 0)
                self.assertEqual([l.split("\t")[1] for l in out.splitlines() if "\t" in l], ["antigravity", "claude"])
                self.assertNotIn("LOCKED", out)

    def test_menu_warns_about_a_harness_whose_terms_do_not_allow_this_session_to_drive_it(self):
        self.multi_catalog(antigravity="oauth", claude="oauth")
        # From a Claude session, Antigravity on its Google sign-in may be a worker (its terms, §6): no warning.
        self.assertNotIn("WARN", self.roles("menu", "--session-harness", "claude")[1])
        # From an Antigravity session, Claude on a subscription may not.
        rc, out = self.roles("menu", "--session-harness", "antigravity")
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines()[2],
                         "WARN claude: signed in with OAuth, and this antigravity session would drive it as a worker: "
                         + self.CLAUDE_TERMS)
        # The same harness on an API key, or broken, warns nothing.
        self.multi_catalog(antigravity="oauth", claude="api-key")
        self.assertNotIn("WARN", self.roles("menu", "--session-harness", "antigravity")[1])

    def test_a_harness_that_does_not_declare_its_terms_warns(self):
        self.multi_catalog(terms=False, antigravity="oauth", claude="oauth")  # a catalog from before terms were kept
        rc, out = self.roles("menu", "--session-harness", "claude")
        self.assertIn("WARN antigravity: signed in with OAuth, and this claude session would drive it as a worker: "
                      "antigravity does not declare that its terms allow another harness to drive it", out)
        rc, out = self.roles("check", "--session-harness", "claude")
        self.assertEqual(rc, 2, out)

    def test_check_from_a_claude_session_with_antigravity_workers_on_oauth_is_ok(self):
        self.multi_catalog(antigravity="oauth", claude="oauth")
        mixed = {**GOOD, "director": "claude:opus@high"}
        rc, out = self.roles("check", "--session-harness", "claude", **mixed)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("WARN", out)
        self.assertNotIn("NOTE", out)

    def test_check_warns_about_a_pick_its_terms_do_not_allow_another_harness_to_drive(self):
        self.multi_catalog(antigravity="oauth", claude="oauth")
        rc, out = self.roles("check", "--session-harness", "antigravity", **self.CLAUDE_CREW)
        self.assertEqual(rc, 2, out)
        self.assertIn("OK director antigravity:big@max", out)
        self.assertIn("WARN crew claude:sonnet@medium is on claude, signed in with OAuth, and this antigravity session "
                      "would drive it as a worker: " + self.CLAUDE_TERMS, out)
        self.assertNotIn("OK crew", out)
        # Accepted, the pick is OK and the warning stays as a note.
        rc, out = self.roles("check", "--session-harness", "antigravity", "--accept-tos-warning", "claude",
                             **self.CLAUDE_CREW)
        self.assertEqual(rc, 0, out)
        self.assertIn("OK crew claude:sonnet@medium", out)
        self.assertIn("NOTE crew claude:sonnet@medium runs despite: is on claude, signed in with OAuth", out)
        self.assertNotIn("WARN", out)
        # Accepting another harness accepts nothing here.
        self.assertEqual(self.roles("check", "--session-harness", "antigravity", "--accept-tos-warning", "antigravity",
                                    **self.CLAUDE_CREW)[0], 2)
        # A run continued from an Antigravity session whose picks are all on Claude warns for each of them.
        rc, out = self.roles("check", "--session-harness", "antigravity", **self.ON_CLAUDE)
        self.assertEqual((rc, out.count("\nWARN ")), (2, 3), out)
        # On an API key, or from a Claude session, nothing warns.
        self.assertEqual(self.roles("check", "--session-harness", "claude", **self.CLAUDE_CREW)[0], 0)
        self.multi_catalog(antigravity="oauth", claude="api-key")
        self.assertEqual(self.roles("check", "--session-harness", "antigravity", **self.CLAUDE_CREW)[0], 0)

    def test_a_warning_with_an_unknown_pick_exits_1(self):
        self.multi_catalog(antigravity="oauth", claude="oauth")
        rc, out = self.roles("check", "--session-harness", "antigravity", **{**self.CLAUDE_CREW, "safety": "zz:g@high"})
        self.assertEqual(rc, 1, out)
        self.assertIn("UNKNOWN safety zz:g@high", out)
        self.assertIn("WARN crew claude:sonnet@medium", out)

    def test_a_warning_never_hides_a_missing_skill(self):
        def setup(c):
            set_terms(c)
            for h in c["harnesses"].values():
                h["auth"] = "oauth"
            c["harnesses"]["claude"]["skills"].pop("red-green")
        cat = json.loads(CATALOG_MULTI.read_text())
        setup(cat)
        self.catalog.write_text(json.dumps(cat))
        rc, out = self.roles("check", "--session-harness", "antigravity", **self.CLAUDE_CREW)
        self.assertEqual(rc, 1, out)
        self.assertIn("MISSING crew claude:sonnet@medium red-green in claude", out)
        self.assertIn("WARN crew claude:sonnet@medium", out)
        rc, out = self.roles("check", "--session-harness", "antigravity", "--accept-tos-warning", "claude",
                             **self.CLAUDE_CREW)
        self.assertEqual(rc, 1, out)
        self.assertIn("MISSING crew claude:sonnet@medium red-green in claude", out)
        self.assertIn("NOTE crew claude:sonnet@medium runs despite:", out)
        self.assertNotIn("OK crew", out)

    def no_session(self, *args):
        """roles.main with a session whose harness cannot be told: no override, no harness ancestor, no variable."""
        with unittest.mock.patch.dict(os.environ, {"MISSION_CONTROL_SESSION_HARNESS": ""}), \
                unittest.mock.patch("harnesses._ancestor_names", return_value=["bash", "sshd"]), \
                unittest.mock.patch.dict(os.environ, {k: "" for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
                                                                      "ANTIGRAVITY_AGENT",
                                                                      "ANTIGRAVITY_CONVERSATION_ID")}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            rc = roles_mod.main(list(args))
        return rc, out.getvalue().strip()

    def test_unknown_session_harness_is_never_guessed(self):
        self.multi_catalog(antigravity="oauth", claude="oauth")
        # The menu does not need the session's harness: it lists every harness, and leaves warnings to check.
        rc, out = self.no_session("menu", "--catalog", str(self.catalog))
        self.assertEqual((rc, [l.split("\t")[1] for l in out.splitlines()]), (0, ["antigravity", "claude"]))
        picks = [x for k, v in self.CLAUDE_CREW.items() for x in (f"--{k}", v)]
        rc, out = self.no_session("check", "--catalog", str(self.catalog), "--jira", "no", *picks)
        self.assertEqual(rc, 1)
        self.assertIn("UNKNOWN session ? cannot tell", out)
        # A pick that would warn from another harness's session is not let through as if it were this one's.
        self.assertIn("WARN crew claude:sonnet@medium cannot tell this session's harness, so it may be another harness "
                      "driving claude, which is signed in with OAuth: " + self.CLAUDE_TERMS, out)
        self.assertEqual(out.count("WARN"), 1, out)
        rc, out = self.no_session("check", "--catalog", str(self.catalog), "--jira", "no", *picks,
                                  "--session-harness", "claude")
        self.assertEqual(rc, 0, out)

    def test_remembered_offers_every_selection_the_catalog_has(self):
        mixed = {**GOOD, "director": "claude:opus@high"}
        self.multi_catalog(antigravity="oauth", claude="oauth")
        for picks in (GOOD, self.ON_CLAUDE, mixed):
            self.save(**picks)
        want = lambda picks: " ".join(f"{k}={v}" for k, v in picks.items())
        for sess in ("antigravity", "claude"):
            self.assertEqual([r[1] for r in self.remembered("--session-harness", sess)[1]],
                             [want(mixed), want(self.ON_CLAUDE), want(GOOD), "new"])
        # Nor does it need the session's harness.
        rc, out = self.no_session("remembered", "--roles", str(self.roles_file), "--catalog", str(self.catalog))
        self.assertEqual((rc, [l.split("\t")[1] for l in out.splitlines()][-1]), (0, "new"))

    def test_to_state_takes_the_selection_saved_last(self):
        self.save(**self.B)
        self.save()
        state = self.d / "state.json"
        state.write_text("{}")
        self.assertEqual(self.roles("to-state", "--state", str(state))[0], 0)
        self.assertEqual(json.loads(state.read_text())["ROLE_CREW"], GOOD["crew"])

    def test_menu_models_and_efforts(self):
        rc, out = self.roles("menu", "--harness", "antigravity")
        self.assertEqual([l.split("\t")[:2] for l in out.splitlines()], [["1", "g"], ["2", "big"], ["3", "small"]])
        rc, out = self.roles("menu", "--harness", "antigravity", "--model", "big")
        self.assertEqual([l.split("\t")[1] for l in out.splitlines()], ["low", "medium", "high", "xhigh", "max"])

    def test_menu_unknown_harness_or_model_names_the_known_ones(self):
        rc, out = self.roles("menu", "--harness", "agy")
        self.assertEqual((rc, out), (1, "UNKNOWN harness agy (known: antigravity)"))
        rc, out = self.roles("menu", "--harness", "antigravity", "--model", "nope")
        self.assertEqual((rc, out), (1, "UNKNOWN model nope for antigravity (known: g, big, small)"))

    def test_to_state_sets_roles_and_crew_top(self):
        self.save()
        state = self.d / "state.json"
        state.write_text(json.dumps({"KEEP": "1"}))
        rc, _ = self.roles("to-state", "--state", str(state))
        self.assertEqual(rc, 0)
        s = json.loads(state.read_text())
        self.assertNotIn("ROLE_CAPCOM", s)
        self.assertEqual((s["ROLE_DIRECTOR"], s["ROLE_SAFETY"], s["ROLE_CREW"]),
                         ("antigravity:big@max", "antigravity:g@high", "antigravity:g@high"))
        self.assertEqual((s["CREW_TOP"], s["CATALOG"], s["KEEP"]), ("xhigh", str(self.catalog), "1"))

    def test_safety_needs_spec_drift_in_a_full_run_only(self):
        # The drift check (run_finish.py) runs on the Range Safety pair.
        self.edit_catalog(lambda c: c["harnesses"]["antigravity"]["skills"].pop("spec-drift"))
        rc, out = self.roles("check")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING safety antigravity:g@high spec-drift in antigravity", out)
        self.assertEqual(self.roles("check", "--mode", "launch-plan")[0], 0)

    def test_execute_plan_mode_requires_execution_skills_only(self):
        def strip_design(c):
            for s in ("mission", "mission-brief", "flight-plan", "wind-tunnel", "flight-readiness", "cross-check",
                      "spec-drift"):
                c["harnesses"]["antigravity"]["skills"].pop(s, None)
        self.edit_catalog(strip_design)
        self.assertEqual(self.roles("check")[0], 1)
        rc, out = self.roles("check", "--mode", "launch-plan")
        self.assertEqual(rc, 0, out)
        self.edit_catalog(lambda c: (strip_design(c), c["harnesses"]["antigravity"]["skills"].pop("launch-plan")))
        rc, out = self.roles("check", "--mode", "launch-plan")
        self.assertEqual(rc, 1)
        self.assertIn("MISSING session antigravity launch-plan", out)

    def test_multi_harness_menu_and_mixed_check(self):
        self.catalog.write_text(CATALOG_MULTI.read_text())
        rc, out = self.roles("menu")
        self.assertEqual(rc, 0)
        self.assertEqual([l.split("\t")[:2] for l in out.splitlines()], [["1", "antigravity"], ["2", "claude"]])

        rc, out = self.roles(
            "check", "--session-harness", "claude",
            jira="yes", director="claude:opus@high", safety="antigravity:g@high", crew="antigravity:g@high",
        )
        self.assertEqual(rc, 0, out)
        self.assertIn("OK session claude", out)
        self.assertIn("OK director claude:opus@high", out)
        self.assertIn("OK safety antigravity:g@high", out)
        self.assertIn("OK crew antigravity:g@high", out)

        cat = json.loads(CATALOG_MULTI.read_text())
        cat["harnesses"]["claude"]["skills"].pop("mission")
        self.catalog.write_text(json.dumps(cat))
        rc, out = self.roles(
            "check", "--session-harness", "claude",
            jira="no", director="claude:opus@high", safety="antigravity:g@high", crew="antigravity:g@high",
        )
        self.assertEqual(rc, 1)
        self.assertIn("MISSING session claude mission in claude: put it in /home/u/.claude/skills", out)


if __name__ == "__main__":
    unittest.main()
