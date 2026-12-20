"""GRM-03 (+GRM-13/17/18/19/42): `oss join --dry-run` previews with no daemon config, writes nothing, shows ~/ paths, and still
reaches the harness checks (codex/opencode session, join-twice/--replace). A real join without config says where bridged.json comes from."""
import contextlib, io, json, os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli, paths  # noqa: E402


def tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


class Fresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.home = self.root / "home"
        (self.home / "bin").mkdir(parents=True)
        for k in ("OSS_DAEMON_CONFIG", "OSS_AGENT"):
            os.environ.pop(k, None)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "OSS_HOME": str(self.home / ".oss"), "PATH": str(self.home / "bin")})
        env.start(); self.addCleanup(env.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
                if not isinstance(e.code, int) and e.code:
                    err.write(str(e.code) + "\n")
        return rc, out.getvalue(), err.getvalue()

    def join(self, harness, agent, *extra):
        return self.run_cli("join", "--harness", harness, "--agent", agent, *extra)


class DryRun(Fresh):
    def test_fresh_machine_previews_with_exit_0_and_writes_nothing(self):
        before = tree(self.root)
        rc, out, err = self.join("opencode", "sunny-bot", "--session", "ses_1", "--dry-run")
        self.assertEqual((rc, err), (0, ""), out)
        self.assertEqual(before, tree(self.root))                   # not even ~/.oss/config.json or the workspace
        self.assertIn("oss join (dry run): sunny-bot on opencode", out)
        self.assertIn("would edit", out)
        self.assertIn("set mcp.servers.oss", out)
        self.assertIn("would write drop-in agents.d/sunny-bot.json", out)
        self.assertIn("would bind on the hub", out)
        self.assertIn("no daemon config yet: bridged.json is created by the installer (curl … | sh", out)
        self.assertIn("--daemon-config PATH", out)
        self.assertIn("OSS_DAEMON_CONFIG", out)
        self.assertIn("nothing was written", out)

    def test_paths_are_home_relative_never_expanded_temp_paths(self):
        rc, out, _ = self.join("opencode", "sunny-bot", "--session", "s", "--scope", "user", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertNotIn(str(self.root), out)
        self.assertNotIn(self.tmp.name, out)
        self.assertIn("~/.config/opencode/opencode.json", out)
        self.assertIn("~/.oss/agents/sunny-bot/token", out)

    def test_custom_oss_home_outside_home_is_shown_as_a_variable(self):
        other = self.root / "elsewhere"
        with mock.patch.dict(os.environ, {"OSS_HOME": str(other)}):
            rc, out, _ = self.join("opencode", "sunny-bot", "--session", "s", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertNotIn(str(other), out)
        self.assertIn("$OSS_HOME/agents/sunny-bot/token", out)

    def test_every_harness_previews(self):
        for h, extra in (("claude", ()), ("opencode", ("--session", "s")), ("codex", ("--session", "t")), ("agy", ("--session", "c")),
                         ("grok", ()), ("kimi", ())):
            with self.subTest(harness=h):
                before = tree(self.root)
                rc, out, err = self.join(h, "bob-1", *extra, "--dry-run")
                self.assertEqual(rc, 0, out + err)
                self.assertEqual(before, tree(self.root))
                self.assertNotIn(str(self.root), out)

    def test_claude_preview_describes_the_plugin_step_and_creates_no_workspace(self):
        rc, out, _ = self.join("claude", "bob-1", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("would install the oss plugin into Claude Code", out)
        self.assertIn("permissions.allow", out)
        self.assertFalse((self.home / ".oss").exists())

    def test_missing_harness_binary_is_a_note_not_a_failure(self):
        rc, out, _ = self.join("opencode", "sunny-bot", "--session", "s", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("note: opencode is not on PATH", out)

    def test_with_a_config_but_no_daemon_it_still_previews_and_does_not_remember_the_config(self):
        cfg = self.root / "bridged.json"
        cfg.write_text(json.dumps({"socket": str(self.root / "none.sock"), "agents": {}}))
        rc, out, _ = self.join("opencode", "sunny-bot", "--session", "s", "--daemon-config", str(cfg), "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("note: the OSS daemon is not answering", out)
        self.assertIn("would reload the daemon", out)
        self.assertFalse((self.home / ".oss" / "config.json").exists())

    def test_hand_wired_agent_is_still_refused_in_a_dry_run(self):
        cfg = self.root / "bridged.json"
        cfg.write_text(json.dumps({"socket": str(self.root / "none.sock"), "agents": {"wired": {"adapter": "claude"}}}))
        rc, _, err = self.join("opencode", "wired", "--session", "s", "--daemon-config", str(cfg), "--dry-run")
        self.assertNotEqual(rc, 0)
        self.assertIn("wired by hand", err)


class ChecksReachableInDryRun(Fresh):
    def test_codex_and_opencode_session_checks(self):
        # GRM-134: a dry run without --session no longer stops at an error: it prints the plan with a placeholder and says what a real join needs, and
        # exits 2 (GRM-88: an invalid plan is not exit 0). The real join still refuses (exit 2).
        for h, word in (("codex", "needs --session <thread id>"), ("opencode", "needs --session <id>")):
            with self.subTest(harness=h):
                rc, out, err = self.join(h, "bob-1", "--dry-run")
                self.assertEqual((rc, err), (2, ""))                 # GRM-88: still not exit 0, but the plan is printed
                self.assertIn(word, out)
                self.assertIn("<your-session-id>", out)
                rc, _, err = self.join(h, "bob-1")
                self.assertEqual(rc, 2)
                self.assertIn(word, err)
        self.assertEqual(self.join("codex", "bob-1", "--session", "t", "--dry-run")[0], 0)

    def test_join_twice_conflict_and_replace(self):
        ws = self.root / "proj"
        ws.mkdir()
        (ws / "opencode.json").write_text(json.dumps({"mcp": {"servers": {"oss": {"type": "local", "command": ["/other"]}}}}))
        before = (ws / "opencode.json").read_text()
        rc, out, err = self.join("opencode", "sunny-bot", "--session", "s", "--workspace", str(ws), "--dry-run")
        self.assertEqual(rc, 1)
        self.assertIn("a real join would stop here", err)
        self.assertIn("--replace", err)
        rc, out, err = self.join("opencode", "sunny-bot", "--session", "s", "--workspace", str(ws), "--dry-run", "--replace")
        self.assertEqual(rc, 0, err)
        self.assertEqual(before, (ws / "opencode.json").read_text())      # neither run touched it
        self.assertFalse((ws / "opencode.json.pre-oss").exists())

    def test_already_joined_agent_is_reported(self):
        d = paths.agent_dir("sunny-bot")
        d.mkdir(parents=True)
        (d / "agent.json").write_text("{}")
        rc, out, _ = self.join("opencode", "sunny-bot", "--session", "s", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("already joined here", out)


class RealJoinWithoutConfig(Fresh):
    def test_error_names_where_bridged_json_comes_from_and_the_next_command(self):
        before = tree(self.root)
        rc, _, err = self.join("opencode", "sunny-bot", "--session", "s")
        self.assertEqual(rc, 1)
        self.assertIn("bridged.json is created by the installer", err)
        self.assertIn("curl … | sh", err)
        self.assertIn("Next: oss join --harness opencode --agent sunny-bot --daemon-config PATH/TO/bridged.json", err)
        self.assertEqual(before, tree(self.root))

    def test_an_explicit_missing_path_keeps_its_own_error(self):
        rc, _, err = self.join("opencode", "sunny-bot", "--session", "s", "--daemon-config", str(self.root / "nope.json"), "--dry-run")
        self.assertNotEqual(rc, 0)
        self.assertIn("not found", err)


if __name__ == "__main__":
    unittest.main()
