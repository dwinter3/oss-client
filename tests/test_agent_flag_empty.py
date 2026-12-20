"""GRM-22: every --agent rejects an empty or whitespace-only name (exit 2); `oss doctor ghost` points at --agent."""
import os, sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402

MSG = "--agent needs a name (got an empty value)"
# each subcommand with every other required argument supplied, so the only thing wrong is the name
CASES = {
    "join": ["join", "--harness", "claude"],
    "leave": ["leave"],
    "doctor": ["doctor"],
    "run": ["run", "--harness", "claude"],
    "capture": ["capture", "--harness", "claude", "--out", "/tmp/oss-grm22-out"],
    "hydrate": ["hydrate", "--harness", "claude", "--workspace", "/tmp/oss-grm22-ws"],
    "recover-key": ["recover-key", "--yes"],   # SEC-INBOX-RECREATE-01
}


class EmptyAgent(Env):
    def setUp(self):
        super().setUp()
        # TEST-FLAKE-01: nothing here may depend on the machine's HOME or the process's cwd (CI runs four of these at once). Both are the test's own.
        home = self.root / "home"
        home.mkdir()
        old_home, old_cwd = os.environ.get("HOME"), os.getcwd()
        os.environ["HOME"] = str(home)
        os.chdir(self.root)
        self.addCleanup(lambda: (os.chdir(old_cwd), os.environ.pop("HOME", None) if old_home is None else os.environ.__setitem__("HOME", old_home)))

    def test_empty_and_whitespace_names_are_exit_2_on_every_subcommand(self):
        for name, base in CASES.items():
            for value in ("", " ", "   ", "\t", " \n "):
                with self.subTest(cmd=name, value=value):
                    rc, out, err = self.run_cli(*base, "--agent", value)
                    self.assertEqual(rc, 2, (out, err))
                    self.assertIn(MSG, err)
                    self.assertIn(f"usage: oss {name}", err)
                    self.assertEqual(out, "")

    def test_the_equals_form_is_rejected_too(self):
        rc, _, err = self.run_cli("doctor", "--agent=")
        self.assertEqual(rc, 2)
        self.assertIn(MSG, err)

    def test_doctor_with_an_empty_name_no_longer_prints_the_generic_summary(self):
        rc, out, err = self.run_cli("doctor", "--agent", "")
        self.assertNotIn("agents=", out)
        self.assertEqual(rc, 2)

    def test_every_agent_flag_in_the_parser_uses_the_validator(self):
        import re
        src = (Path(__file__).resolve().parents[1] / "oss" / "cli.py").read_text()
        flags = re.findall(r'add_argument\("--agent"[^\n]*', src)
        self.assertEqual(len(flags), len(CASES))
        for line in flags:
            self.assertIn("type=_agent_name", line)

    def test_valid_names_are_unchanged(self):
        rc, out, err = self.join("claude", "t-ok", "--share-logs", "no", "--workspace", str(self.root / "p"))
        self.assertEqual(rc, 0, f"join exited {rc}\n--- stdout ---\n{out}\n--- stderr ---\n{err}\n--- fake-harness calls ---\n"
                                f"{self.calls.read_text() if self.calls.exists() else '(none)'}\n--- daemon log ---\n{self.daemon_log[-10:]}")
        rc, out, _ = self.run_cli("doctor", "--agent", "t-ok")
        self.assertIn("oss doctor t-ok", out)
        rc, out, _ = self.run_cli("run", "--harness", "claude", "--agent", "t-ok", "--print")
        self.assertEqual(rc, 0)
        self.assertIn(self.run_cli("doctor")[0], (0, 1))
        self.assertEqual(self.run_cli("leave", "--agent", "t-ok")[0], 0)

    def test_existing_name_rules_still_apply_after_the_validator(self):
        rc, _, err = self.run_cli("doctor", "--agent", "changeme")
        self.assertNotEqual(rc, 0)
        self.assertIn("placeholder", err)


class DoctorBareWord(Env):
    def test_bare_word_points_at_the_flag(self):
        for argv in (("doctor", "ghost"), ("doctor", "ghost", "--json"), ("doctor", "--json", "ghost"), ("doctor", "--agent", "a", "ghost")):
            with self.subTest(argv=argv):
                rc, out, err = self.run_cli(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("doctor takes no agent name; did you mean `oss doctor --agent ghost`?", err)
                self.assertNotIn("unrecognized arguments", err)
                self.assertEqual(out, "")

    def test_unknown_flags_on_doctor_keep_their_existing_error(self):
        rc, _, err = self.run_cli("doctor", "--bogus")
        self.assertEqual(rc, 2)
        self.assertIn("--bogus", err)
        self.assertNotIn("did you mean `oss doctor --agent", err)

    def test_other_commands_are_not_given_the_doctor_hint(self):
        rc, _, err = self.run_cli("status", "ghost")
        self.assertEqual(rc, 2)
        self.assertNotIn("doctor takes no agent name", err)


if __name__ == "__main__":
    unittest.main()
