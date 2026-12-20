"""GRM-43: a bare command that has required arguments keeps argparse's "the following arguments are required: ..." text and then gets the
`Run 'oss <cmd> --help' for all options.` pointer and the command's example, once, exit 2. join's own wording is unchanged; commands with no required
arguments are unchanged. Fakes only: no Keychain, no `security`, no network, no hub."""
import sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh  # noqa: E402

REQUIRED = {"run": "--agent", "capture": "--harness, --out", "hydrate": "--harness, --workspace", "push": "--scope", "pull": "--scope, --out",
            "self-install": "--wheel"}


class MissingArgs(Fresh):
    def setUp(self):
        super().setUp()
        for t in (mock.patch("socket.socket.connect", side_effect=AssertionError("network")), mock.patch("subprocess.run", side_effect=AssertionError("ran a program"))):
            t.start()
            self.addCleanup(t.stop)

    def test_each_command_with_required_args_gets_the_pointer_and_example_once_with_exit_2(self):
        for cmd, missing in REQUIRED.items():
            with self.subTest(cmd=cmd):
                rc, out, err = self.run_cli(cmd)
                text = out + err
                self.assertEqual(rc, 2, text)
                self.assertIn(f"oss {cmd}: error: the following arguments are required: {missing}.", text)   # argparse's own text comes first
                self.assertEqual(text.count(f"Run 'oss {cmd} --help' for all options."), 1)
                self.assertEqual(text.count("Example: "), 1)
                self.assertIn(f"Example: {cli._EXAMPLES[cmd]}", text)
                for root in (str(self.root), str(self.home), "/private/", "/Users/"):
                    self.assertNotIn(root, text)

    def test_a_partly_given_command_names_only_what_is_missing(self):
        rc, out, err = self.run_cli("capture", "--harness", "claude")
        self.assertEqual(rc, 2)
        self.assertIn("the following arguments are required: --out.", out + err)
        self.assertIn("Example: oss capture --harness claude --out my-records", out + err)

    def test_joins_own_wording_is_unchanged(self):
        rc, out, err = self.run_cli("join")
        self.assertEqual(rc, 2)
        self.assertIn("oss join: error: oss join needs both --harness and --agent (missing: --harness, --agent). Example: oss join --harness claude --agent my-agent-name. "
                      "Run 'oss join --help' for all options", out + err)
        self.assertEqual((out + err).count("Run 'oss join --help'"), 1)

    def test_commands_with_no_required_arguments_are_unchanged(self):
        for argv in (("status",), ("whoami",), ("doctor", "--agent", "not-joined"), ("uninstall", "--dry-run")):
            with self.subTest(argv=argv):
                rc, out, err = self.run_cli(*argv)
                self.assertNotIn("the following arguments are required", out + err)
                self.assertNotIn("for all options", out + err)


if __name__ == "__main__":
    unittest.main()
