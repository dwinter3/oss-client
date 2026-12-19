"""GRM-84, GRM-85, GRM-86, GRM-88: `oss join` first-run UX. Each test says what main already did (the gremlin ran installed v0.1.4)."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402


class JoinUx(Env):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OSS_DAEMON_CONFIG", None)

    def cli(self, *argv):
        rc, out, err = self.run_cli(*argv)
        return rc, out, err, out + err

    def no_leaks(self, blob):
        for secret in (str(self.home), str(self.root), str(self.uhome), "not-a-real-key", "token"):
            if secret == "token":
                self.assertNotIn("token:", blob.replace("token ->", ""))
                continue
            self.assertNotIn(secret, blob)

    def test_grm84_a_reserved_name_is_refused_before_any_config_check(self):
        """Already passes on main: exit 2 and the reserved-name message, even with no daemon config and for a codex agent with no session."""
        for name in ("agent", "test"):
            for extra in ((), ("--session", "th_1")):
                rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "codex", "--agent", name, *extra)
                self.assertEqual(rc, 2, blob)
                self.assertIn("reserved placeholder name", blob)
                self.assertNotIn("daemon config", blob)
                self.assertNotIn("--session", blob)
                self.assertEqual(out, "")

    def test_grm85_smart_quotes_are_named_and_hinted(self):
        """Matched pair around a whole name is stripped (main). A stray smart quote is refused by U+code; the new hint says what to do."""
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "claude", "--agent", "\u201cbob")
        self.assertEqual(rc, 2, blob)
        self.assertIn("U+201C", blob)
        self.assertIn("Smart quotes typed; use plain characters.", blob)
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "claude", "--agent", "bo\u201db")
        self.assertEqual(rc, 2, blob)
        self.assertIn("Smart quotes typed; use plain characters.", blob)
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "claude", "--agent", "\u201cbob\u201d")
        self.assertEqual(rc, 0, blob)                                    # a surrounding pair is stripped: this is bob
        self.assertIn("bob on claude", out)
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "claude", "--agent", "b\u2013b")
        self.assertEqual(rc, 2, blob)
        self.assertNotIn("Smart quotes", blob)                           # a dash is not a quote

    def test_grm86_a_typographic_dash_on_a_flag_is_named_for_every_subcommand(self):
        """Already passes on main (one argv pre-scan before the command lookup). Pinned for join and the other subcommands."""
        for dash, code in (("\u2013", "U+2013"), ("\u2014", "U+2014"), ("\u2212", "U+2212")):
            for argv in (("join", "--harness", "claude", dash + "agent", "bob"), ("status", dash + "json"), ("doctor", dash + "json"),
                         ("leave", dash + "agent", "bob"), (dash + "version",)):
                with self.subTest(dash=code, argv=argv):
                    rc, out, err, blob = self.cli(*argv)
                    self.assertEqual(rc, 2, blob)
                    self.assertIn(code, blob)
                    self.assertIn("not a plain -", blob)
                    self.assertIn("Did you mean --", blob)
                    self.assertNotIn("--agent required", blob)
                    self.assertNotIn("the following arguments are required", blob)
        rc, out, err, blob = self.cli("join", "--harness", "claude", "\u2013agent", "bob")
        self.assertIn("Did you mean --agent?", blob)

    def test_grm88_a_dry_run_with_no_daemon_config_prints_the_plan_and_exits_0(self):
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "codex", "--agent", "bob", "--session", "th_1")
        self.assertEqual(rc, 0, blob)
        self.assertIn("plan: harness codex, agent bob, scope user, workspace ", out)
        self.assertIn("/agents/bob/workspace", out)
        self.assertIn("daemon config: none yet", out)
        self.assertIn("bridged.json", out)
        self.assertIn("installer", out)                                   # how the config is created
        self.assertIn("--daemon-config PATH", out)
        self.assertIn("would write", out)
        self.assertIn("no changes made", out)
        self.assertIn("Exit 0 means the plan is valid", out)
        self.assertEqual(err, "")
        self.no_leaks(blob)
        self.assertEqual(sorted(p.name for p in self.ossh.rglob("agent.json")), [])      # nothing was written

    def test_grm88_the_plan_names_the_hub_host_and_config_path_when_a_config_exists(self):
        cfg = json.loads(self.cfg.read_text())
        cfg["store_api"] = "https://hub.example.test/v1?key=SECRET"
        self.cfg.write_text(json.dumps(cfg))
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "claude", "--agent", "bob", "--daemon-config", str(self.cfg))
        self.assertEqual(rc, 0, blob)
        self.assertIn("hub hub.example.test", out)
        self.assertIn("daemon config: would use", out)
        self.assertNotIn("SECRET", blob)
        self.assertNotIn("not-a-real-key", blob)
        self.assertNotIn("/v1", out.split("daemon config:", 1)[1].splitlines()[0])
        self.assertFalse((self.ossh / "agents" / "bob" / "agent.json").exists())

    def test_grm88_the_exit_codes_are_in_the_help_and_an_invalid_plan_is_not_exit_0(self):
        rc, out, err, blob = self.cli("join", "--help")
        flat = " ".join(out.split())
        self.assertIn("exit 0 if the plan is valid, 2 for a bad name or option, 1 if a real join would stop", flat)
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "codex", "--agent", "bob")      # codex needs a thread: not a valid plan
        self.assertEqual(rc, 2, blob)
        rc, out, err, blob = self.cli("join", "--dry-run", "--harness", "claude", "--agent", "bob", "--daemon-config", str(self.root / "missing.json"))
        self.assertEqual(rc, 1, blob)


if __name__ == "__main__":
    unittest.main()
