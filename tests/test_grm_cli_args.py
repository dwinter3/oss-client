"""GRM-61, GRM-89, GRM-90: argument-error UX. Each test says what main already did (the gremlin ran installed v0.1.4)."""
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402


class CliArgs(Env):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def test_grm61_v_is_version_and_bare_oss_lists_the_commands(self):
        """-v is an alias of --version already on main (nothing in the CLI uses -v for verbose). Bare `oss` now lists the commands."""
        for flag in ("-v", "-V", "--version"):
            rc, out, err = self.run_cli(flag)
            self.assertEqual(rc, 0, err)
            self.assertTrue(out.startswith("oss "), out)
            self.assertNotIn("required", out + err)
        rc, out, err = self.run_cli()
        self.assertEqual(rc, 2)
        self.assertIn("no command given", err)
        self.assertNotIn("the following arguments are required", err)
        self.assertNotIn("cmd", err.replace("command", ""))
        self.assertIn("commands:", err)
        for name in ("join", "doctor", "status", "hydrate", "leave"):
            self.assertRegex(err, rf"(?m)^  {name}\s+\S")
        self.assertIn("oss help", err)
        for line in err.split("commands:", 1)[1].split("\n\n")[0].strip().splitlines():
            self.assertLessEqual(len(line), 2 + 13 + 72, line)           # one short line each
        self.assertEqual(out, "")
        for secret in (str(self.home), str(self.root)):
            self.assertNotIn(secret, err)

    def test_grm89_an_unexpected_argument_prints_that_commands_usage_and_hint(self):
        """Already on main: doctor names the fix, and every other subcommand prints its own usage line. Pinned for all of them."""
        rc, out, err = self.run_cli("doctor", "foo")
        self.assertEqual(rc, 2)
        self.assertIn("usage: oss doctor", err)
        self.assertIn("did you mean `oss doctor --agent foo`?", err)
        self.assertNotIn("usage: oss [-h]", err)
        self.assertNotIn("unrecognized arguments", err)
        for cmd in ("status", "leave", "whoami", "who", "update", "uninstall"):
            with self.subTest(cmd=cmd):
                rc, out, err = self.run_cli(cmd, "zzz")
                self.assertEqual(rc, 2, err)
                self.assertTrue(err.startswith(f"usage: oss {cmd}"), err)
                self.assertIn(f"oss {cmd}: error: unrecognized arguments: zzz. Run 'oss {cmd} --help' for options.", err)
                self.assertNotIn("usage: oss [-h]", err)

    def test_grm90_hydrate_reports_both_a_missing_in_and_a_missing_workspace_and_exits_2(self):
        """Main already validated --in before --workspace (exit 2); the workspace was never mentioned. Both are now named, --in first."""
        missing_in = self.root / "nope-in"
        rc, out, err = self.run_cli("hydrate", "--harness", "codex", "--in", str(missing_in), "--workspace", str(self.root / "nodir"))
        self.assertEqual(rc, 2)
        self.assertEqual(err.strip(), f"oss: --in {missing_in}: no such directory; workspace {self.root / 'nodir'} does not exist; nothing was written")
        rc, out, err = self.run_cli("hydrate", "--harness", "codex", "--workspace", "nodir")      # --in omitted: its default is the one reported
        self.assertEqual(rc, 2)
        self.assertIn("no such directory; workspace nodir does not exist; nothing was written", err)
        self.assertLess(err.index("--in"), err.index("workspace nodir"))
        f = self.root / "afile"
        f.write_text("x")
        rc, out, err = self.run_cli("hydrate", "--harness", "codex", "--in", str(missing_in), "--workspace", str(f))
        self.assertEqual(rc, 2)
        self.assertIn("is not a directory; nothing was written", err)
        # each alone keeps its old message and exit code (GRM-80, GRM-40)
        ind = self.root / "in"
        ind.mkdir()
        rc, out, err = self.run_cli("hydrate", "--harness", "codex", "--in", str(ind), "--workspace", str(self.root / "nodir"))
        self.assertEqual((rc, err.strip()), (2, f"oss: workspace {self.root / 'nodir'} does not exist; nothing was written"))
        ws = self.root / "ws"
        ws.mkdir()
        rc, out, err = self.run_cli("hydrate", "--harness", "codex", "--in", str(missing_in), "--workspace", str(ws))
        self.assertEqual((rc, err.strip()), (2, f"oss: --in {missing_in}: no such directory"))
        self.assertEqual(list(ws.iterdir()), [])
        rc, out, err = self.run_cli("hydrate", "--help")
        self.assertIn("if both are wrong, both are named in one message", " ".join(out.split()))


if __name__ == "__main__":
    unittest.main()
