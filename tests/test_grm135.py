"""GRM-135 / GRM-33: an error names a path as the user typed it (or home-relative), never the resolved absolute temp or home root;
`oss doctor` prints home as ~ form; `oss leave --help` says what leave removes and keeps. Fakes only: no Keychain, no `security`, no network, no hub."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh  # noqa: E402


class TypedPaths(Fresh):
    def setUp(self):
        super().setUp()
        self.work = self.root / "lab" / "tmpabc"
        self.work.mkdir(parents=True)
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)
        for t in (mock.patch("socket.socket.connect", side_effect=AssertionError("network")), mock.patch("subprocess.run", side_effect=AssertionError("ran a program"))):
            t.start()
            self.addCleanup(t.stop)

    def no_abs(self, text):
        for root in (str(self.root), str(self.work), os.path.realpath(self.root), "/private/var", "/Users/"):
            self.assertNotIn(root, text)

    def test_a_bad_relative_daemon_config_is_echoed_as_typed(self):
        rc, out, err = self.run_cli("join", "--dry-run", "--harness", "claude", "--agent", "sunny", "--daemon-config", "x.json")
        self.assertEqual(rc, 1)
        self.assertIn("oss: daemon config x.json not found", out + err)
        self.no_abs(out + err)

    def test_a_bad_absolute_config_under_home_is_home_relative(self):
        rc, out, err = self.run_cli("join", "--dry-run", "--harness", "claude", "--agent", "sunny", "--daemon-config", str(self.home / "cfg" / "bridged.json"))
        self.assertEqual(rc, 1)
        self.assertIn("daemon config ~/cfg/bridged.json not found", out + err)
        self.no_abs(out + err)

    def test_a_remembered_config_that_vanished_is_shown_home_relative(self):
        (self.home / ".oss").mkdir()
        (self.home / ".oss" / "config.json").write_text(json.dumps({"daemon_config": str(self.home / "gone.json")}))
        rc, out, err = self.run_cli("join", "--dry-run", "--harness", "claude", "--agent", "sunny")
        self.assertIn("daemon config ~/gone.json not found", out + err)
        self.no_abs(out + err)

    def test_a_workspace_path_is_shown_home_relative_in_the_plan(self):
        cfg = self.home / "b.json"
        cfg.write_text(json.dumps({"agents": {}}))
        with mock.patch.object(cli, "ask", return_value=None):      # the daemon is a fake that does not answer
            rc, out, err = self.run_cli("join", "--dry-run", "--harness", "claude", "--agent", "sunny", "--daemon-config", str(cfg), "--workspace", str(self.home / "ws"))
        self.assertIn("workspace ~/ws", out)
        self.no_abs(out + err)

    def test_a_hand_wired_agent_error_names_the_config_home_relative(self):
        cfg = self.home / "b.json"
        cfg.write_text(json.dumps({"agents": {"sunny": {}}}))
        with self.assertRaises(SystemExit) as cm:
            with mock.patch.object(cli, "ask", return_value=None):
                cli.main(["join", "--harness", "claude", "--agent", "sunny", "--daemon-config", str(cfg)])
        self.assertIn("is wired by hand in ~/b.json", str(cm.exception))
        self.no_abs(str(cm.exception))

    def test_doctor_prints_home_as_a_short_form(self):
        rc, out, err = self.run_cli("doctor")
        first = out.splitlines()[0]
        self.assertIn("home=~/.oss", first)
        self.no_abs(out + err)

    def test_pretty_hides_the_home_and_oss_home_roots(self):
        for p in (self.home / "a" / "b", self.home / ".oss" / "agents" / "x"):
            self.no_abs(cli._pretty(p))
        self.assertEqual(cli._pretty(self.home / "a"), "~/a")
        self.assertEqual(cli._pretty(self.home / ".oss" / "x"), "~/.oss/x")


class LeaveHelp(Fresh):
    def test_leave_help_describes_both_options_and_what_is_removed_and_kept(self):
        rc, out, err = self.run_cli("leave", "--help")
        flat = " ".join((out + err).split())
        self.assertEqual(rc, 0)
        self.assertIn("--agent AGENT the agent to remove", flat)
        self.assertIn("--keep-binding keep the agent's hub binding and token file", flat)
        self.assertIn("The oss client itself stays installed, and your daemon is not stopped or restarted", flat)
        self.assertIn("the daemon drop-in is removed", flat)
        self.assertIn("~/.oss/agents/NAME is deleted", flat)


if __name__ == "__main__":
    unittest.main()
