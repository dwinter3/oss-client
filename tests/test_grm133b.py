"""GRM-133b: every subcommand has a short example that the real parser accepts, and a bad --harness (join, run, capture, hydrate) gets the same
pointer + example as any other usage error, with its own message first and exit 2. Fakes only: every command handler is replaced by a stub, so no
Keychain, no `security`, no network, no hub, no subprocess."""
import re, shlex, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh  # noqa: E402


def commands(run_cli):
    rc, out, err = run_cli("--help")
    block = (out + err).split("COMMAND", 1)[1].split("\n\n", 1)[1] if "COMMAND" in (out + err) else ""
    return sorted(set(re.findall(r"^    ([a-z][a-z-]*)\s{2,}", out + err, re.M)))


class Examples(Fresh):
    def setUp(self):
        super().setUp()
        self.calls = []
        for name in [n for n in dir(cli) if n.startswith("cmd_")]:
            p = mock.patch.object(cli, name, side_effect=lambda a, _n=name: self.calls.append(_n) or 0)
            p.start()
            self.addCleanup(p.stop)

    def test_every_listed_command_has_an_example_and_the_parser_accepts_it(self):
        cmds = commands(self.run_cli)
        self.assertGreaterEqual(len(cmds), 16, cmds)
        for cmd in cmds:
            with self.subTest(cmd=cmd):
                ex = cli._EXAMPLES.get(cmd)
                self.assertTrue(ex, f"{cmd} has no example in cli._EXAMPLES")
                self.assertTrue(ex.startswith(f"oss {cmd}"), ex)
                self.calls.clear()
                rc, out, err = self.run_cli(*shlex.split(ex)[1:])
                self.assertEqual(rc, 0, f"{ex!r}: {out}{err}")
                self.assertEqual(self.calls, ["cmd_" + cmd.replace("-", "_")], ex)

    def test_no_example_names_an_absolute_path(self):
        for cmd, ex in cli._EXAMPLES.items():
            self.assertNotRegex(ex, r"(^|\s)(/|~)", ex)

    def test_a_usage_error_shows_the_example_for_each_command_that_has_one(self):
        for cmd in ("hydrate", "push", "pull", "uninstall", "who", "self-install", "devices", "update"):
            with self.subTest(cmd=cmd):
                rc, out, err = self.run_cli(cmd, "--no-such-flag")
                self.assertEqual(rc, 2)
                self.assertIn(f"Run 'oss {cmd} --help'", out + err)


class HarnessErrors(Fresh):
    def blob(self, *argv):
        rc, out, err = self.run_cli(*argv)
        text = out + err
        for root in (str(self.root), str(self.home), "/private/", "/Users/"):
            self.assertNotIn(root, text)
        return rc, text

    def test_a_close_typo_keeps_its_message_and_gains_the_pointer_and_example(self):
        for argv, ex, valid in ((("join", "--harness", "cluade", "--agent", "sunny"), cli.JOIN_EXAMPLE, "agy, claude, codex, grok, kimi, opencode"),
                                (("run", "--harness", "cluade", "--agent", "sunny"), "oss run claude --agent my-agent-name", "claude, opencode"),
                                (("run", "cluade", "--agent", "sunny"), "oss run claude --agent my-agent-name", "claude, opencode"),
                                (("capture", "--harness", "cluade", "--out", "o"), "oss capture --harness claude --out my-records", "claude, codex"),
                                (("hydrate", "--harness", "cluade", "--workspace", "w"), "oss hydrate --harness claude --in my-records --workspace my-project", "claude, codex")):
            with self.subTest(argv=argv):
                rc, t = self.blob(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("unknown harness 'cluade'. Did you mean 'claude'? Choose from: ", t)    # the original text, first
                self.assertIn(valid, t)
                self.assertIn(f"Run 'oss {argv[0]} --help' for all options.", t)
                self.assertIn(f"Example: {ex}", t)

    def test_no_close_match_has_no_did_you_mean_but_the_pointer_and_example(self):
        for argv in (("join", "--harness", "zzzz", "--agent", "sunny"), ("run", "--harness", "zzzz", "--agent", "sunny"),
                     ("capture", "--harness", "zzzz", "--out", "o"), ("hydrate", "--harness", "zzzz", "--workspace", "w")):
            with self.subTest(argv=argv):
                rc, t = self.blob(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("invalid harness 'zzzz' (choose from: ", t)
                self.assertNotIn("Did you mean", t)
                self.assertIn(f"Run 'oss {argv[0]} --help'", t)
                self.assertIn("Example: oss ", t)

    def test_the_error_is_not_doubled_and_alias_spellings_still_work(self):
        rc, t = self.blob("join", "--harness", "cluade", "--agent", "sunny")
        self.assertEqual(t.count("Run 'oss join --help'"), 1)
        with mock.patch.object(cli, "cmd_join", return_value=0):
            self.assertEqual(self.run_cli("join", "--harness", "Claude Code", "--agent", "sunny")[0], 0)


if __name__ == "__main__":
    unittest.main()
