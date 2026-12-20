"""GRM-133 / GRM-138 / GRM-136: first-timer usage errors. A bad command or choice gets a did-you-mean (difflib over the real names), a
`Run 'oss <cmd> --help'` pointer and one short example, and still exits 2. `oss agent add` / `add-agent` get the join hint (never a command).
A bad agent name is a usage error (exit 2) for every command that takes --agent. Fakes only: no Keychain, no `security`, no network, no hub."""
import socket, sys, unittest, urllib.request  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh  # noqa: E402

HINT = "to add an agent, use: oss join --harness H --agent NAME (try --dry-run first)"
SHAPE = "--agent must be 2-48 chars of a-z 0-9 _ - and start with a letter or digit"


class UsageErrors(Fresh):
    def setUp(self):
        super().setUp()
        def boom(*a, **k):
            raise AssertionError("a usage error contacted something")
        for t in (mock.patch.object(socket.socket, "connect", boom), mock.patch.object(urllib.request, "urlopen", boom),
                  mock.patch("subprocess.run", side_effect=AssertionError("ran a program")), mock.patch("subprocess.Popen", side_effect=AssertionError("ran a program"))):
            t.start()
            self.addCleanup(t.stop)

    def blob(self, *argv):
        rc, out, err = self.run_cli(*argv)
        text = out + err
        for home in (str(self.root), str(self.home), "/Users/", "/home/"):
            self.assertNotIn(home, text)            # no absolute home path in any message
        return rc, text

    # GRM-133
    def test_a_mistyped_command_gets_did_you_mean_a_pointer_and_an_example_with_exit_2(self):
        rc, t = self.blob("statu")
        self.assertEqual(rc, 2)
        self.assertIn("Did you mean 'status'?", t)
        self.assertIn("Run 'oss status --help'", t)
        self.assertIn("Example: oss status", t)

    def test_nothing_close_gives_no_did_you_mean_but_a_pointer_and_an_example(self):
        rc, t = self.blob("qzxvw")
        self.assertEqual(rc, 2)
        self.assertNotIn("Did you mean", t)
        self.assertIn("Run 'oss --help'", t)
        self.assertIn("for example: oss status", t)

    def test_an_invalid_choice_gets_did_you_mean_the_help_pointer_and_an_example(self):
        for argv, pick, ptr in ((("capture", "--harness", "claude", "--out", "o", "--scope", "persnal"), "personal", "oss capture --help"),
                                (("devices", "lst"), "list", "oss devices --help"),
                                (("join", "--harness", "claude", "--agent", "sunny", "--share-logs", "ys"), "yes", "oss join --help")):
            with self.subTest(argv=argv):
                rc, t = self.blob(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("invalid choice", t)
                self.assertIn(f"Did you mean {pick!r}?", t)
                self.assertIn(f"Run '{ptr}'", t)
                self.assertIn("Example: oss ", t)

    def test_an_invalid_choice_with_nothing_close_has_no_did_you_mean(self):
        rc, t = self.blob("capture", "--harness", "claude", "--out", "o", "--scope", "zzzzzz")
        self.assertEqual(rc, 2)
        self.assertIn("invalid choice", t)
        self.assertNotIn("Did you mean", t)
        self.assertIn("Run 'oss capture --help'", t)

    # GRM-138
    def test_agent_and_add_words_point_at_join_and_are_not_commands(self):
        for argv in (("agent",), ("agent", "add", "sunny"), ("add", "sunny"), ("add",), ("add-agent", "sunny"), ("agent-add", "sunny"), ("create-agent", "x"), ("new-agent",)):
            with self.subTest(argv=argv):
                rc, t = self.blob(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("oss join --harness", t)
                self.assertIn("--agent NAME", t)
                self.assertIn("(try --dry-run first)", t)
        rc, t = self.blob("add-agent", "sunny")
        self.assertIn(HINT[0].upper() + HINT[1:], t)
        self.assertNotIn("Did you mean 'status'", t)      # add-agent used to be matched to `status`
        self.assertNotIn("add-agent", cli.cli_args.CMD_ALIASES)

    def test_the_hint_creates_nothing(self):
        before = sorted(p.name for p in self.root.rglob("*"))
        self.blob("add-agent", "sunny")
        self.assertEqual(sorted(p.name for p in self.root.rglob("*")), before)

    # GRM-136
    def test_a_bad_agent_name_is_exit_2_with_the_rule_message_for_every_command_that_takes_one(self):
        for argv in (("join", "--harness", "claude", "--agent", "Bad Name"), ("leave", "--agent", "Bad Name"), ("doctor", "--agent", "Bad Name"),
                     ("run", "claude", "--agent", "Bad Name"), ("capture", "--harness", "claude", "--out", "o", "--agent", "Bad Name"),
                     ("join", "--harness", "claude", "--agent", "x"), ("leave", "--agent", "UPPER")):
            with self.subTest(argv=argv):
                rc, t = self.blob(*argv)
                self.assertEqual(rc, 2, t)
                self.assertIn(SHAPE, t)

    def test_a_good_name_that_is_not_joined_is_still_exit_1(self):
        rc, t = self.blob("leave", "--agent", "not-joined-yet")
        self.assertEqual(rc, 1)
        self.assertIn("not joined", t)


if __name__ == "__main__":
    unittest.main()
