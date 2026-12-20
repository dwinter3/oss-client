"""GRM-134 (+GRM-137, GRM-139): `oss join --harness H --agent NAME --dry-run` shows the plan to a first-time user with NO daemon config and NO session id,
exit 0, writes nothing, contacts nothing, and keeps the home-hiding rule. A real join behaves as before. Fakes only: no Keychain, no `security`, no network."""
import contextlib, io, os, socket, sys, tempfile, unittest, urllib.request  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh, tree  # noqa: E402


class FirstTimerDryRun(Fresh):
    def setUp(self):
        super().setUp()
        self.calls = []

        def boom(*a, **k):
            self.calls.append(a)
            raise AssertionError("a dry run contacted something")
        for target in (mock.patch.object(cli, "ask", boom), mock.patch.object(socket.socket, "connect", boom),
                       mock.patch.object(urllib.request, "urlopen", boom), mock.patch("subprocess.run", side_effect=AssertionError("a dry run ran a program")),
                       mock.patch("subprocess.Popen", side_effect=AssertionError("a dry run ran a program"))):
            target.start()
            self.addCleanup(target.stop)

    def assert_plan(self, out, harness, agent):
        self.assertIn(f"oss join (dry run): {agent} on {harness}", out)
        self.assertIn(f"plan: harness {harness}, agent {agent}", out)
        self.assertIn("workspace ~/.oss/agents/" + agent + "/workspace", out)
        self.assertIn("daemon config: none yet (created on first real join)", out)
        self.assertIn("hub host is not known", out)
        self.assertIn("never registers, claims or contacts the hub", out)
        self.assertIn("would write ~/.oss/agents/" + agent + "/agent.json", out)
        self.assertIn("would write drop-in agents.d/" + agent + ".json", out)
        self.assertIn("nothing was written", out)

    def test_repro_codex_without_config_or_session(self):
        before = tree(self.root)
        rc, out, err = self.join("codex", "sunny-side", "--dry-run")
        self.assertEqual((rc, err), (2, ""), out)                                    # GRM-88: not a valid plan until a thread is given, but it IS shown
        self.assert_plan(out, "codex", "sunny-side")
        self.assertIn("This plan is not valid yet: codex needs --session <thread id>", out)
        self.assertIn("Exit 2 until you pass it", out)
        self.assertNotIn("Exit 0 means the plan is valid", out)
        self.assertIn("note: codex needs --session <thread id>", out)
        self.assertIn("shown below as <your-session-id>", out)
        self.assertEqual(before, tree(self.root))
        self.assertEqual(self.calls, [])

    def test_repro_claude_without_config(self):
        before = tree(self.root)
        rc, out, err = self.join("claude", "sunny", "--dry-run")
        self.assertEqual((rc, err), (0, ""), out)
        self.assert_plan(out, "claude", "sunny")
        self.assertNotIn("<your-session-id>", out)
        self.assertEqual(before, tree(self.root))
        self.assertEqual(self.calls, [])

    def test_every_session_harness_previews_without_a_session(self):
        for h, word in (("opencode", "needs --session <id>"), ("agy", "needs --conversation <id>")):
            with self.subTest(harness=h):
                rc, out, err = self.join(h, "sunny-x", "--dry-run")
                self.assertEqual((rc, err), (2, ""), out)
                self.assertIn(word, out)
                self.assertIn("<your-session-id>", out)

    def test_with_a_session_the_plan_is_valid_exit_0_and_has_no_placeholder(self):
        rc, out, err = self.join("codex", "sunny-side", "--session", "th_1", "--dry-run")
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn("<your-session-id>", out)
        self.assertIn("Exit 0 means the plan is valid", out)

    def test_nothing_is_written_not_even_config_or_home(self):
        before = tree(self.root)
        for h in ("claude", "codex", "opencode", "agy", "grok"):
            self.join(h, "sunny-x", "--dry-run")
        self.assertEqual(before, tree(self.root))
        self.assertFalse((self.home / ".oss").exists())
        self.assertFalse((self.home / ".oss" / "config.json").exists())

    def test_paths_never_show_the_absolute_home(self):
        for h in ("claude", "codex"):
            rc, out, err = self.join(h, "sunny-x", "--dry-run")
            self.assertEqual(rc, 0 if h == "claude" else 2)
            for text in (out, err):
                self.assertNotIn(str(self.home), text)
                self.assertNotIn(str(self.root), text)
                self.assertNotRegex(text, r"/Users/[^/\s]+")

    def test_the_real_join_without_config_is_unchanged(self):
        for h, extra in (("claude", ()), ("codex", ("--session", "t"))):
            rc, out, err = self.join(h, "sunny-x", *extra)
            self.assertEqual(rc, 1, (h, out, err))
            self.assertIn("no daemon config yet", err)
            self.assertIn("--daemon-config PATH/TO/bridged.json", err)
        rc, _, err = self.join("codex", "sunny-x")                                   # and a real join still needs its session
        self.assertEqual(rc, 2)
        self.assertIn("needs --session <thread id>", err)
        self.assertFalse((self.home / ".oss" / "agents").exists())

    def test_a_bad_name_is_still_refused_in_a_dry_run(self):
        self.assertEqual(self.join("claude", "Bad Name", "--dry-run")[0], 2)
        self.assertEqual(self.join("claude", "your-agent", "--dry-run")[0], 2)


if __name__ == "__main__":
    unittest.main()
