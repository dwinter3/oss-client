"""GRM-168: `oss capture claude` (the harness given as a positional) says the word was not taken as the harness, one line before the usual usage error. Exit code 2,
the argparse error and the example are unchanged; a word that is not a harness gives today's output."""
import contextlib, io, sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_grm79 import invoke  # noqa: E402
from oss import cli  # noqa: E402


class PositionalHarness(unittest.TestCase):
    def test_each_command_with_a_harness_option_names_the_positional(self):
        for cmd, more in (("capture", ["--out", "x"]), ("capture", []), ("hydrate", ["--workspace", "w"]), ("hydrate", [])):
            for word, shown in (("claude", "claude"), ("codex", "codex"), ("CLAUDE", "claude")):
                with self.subTest(cmd=cmd, word=word, more=more):
                    rc, out, err = invoke(cmd, word, *more)
                    self.assertEqual(rc, 2)
                    hint = f"oss {cmd}: {word!r} is not an option; did you mean --harness {shown}?"
                    self.assertEqual(err.count(hint), 1, err)
                    self.assertLess(err.index(hint), err.index("usage:"), "the hint comes before the usage error")
                    self.assertIn("the following arguments are required: --harness", err)
                    self.assertIn(f"Run 'oss {cmd} --help' for all options. Example: oss {cmd} --harness claude", err)

    def test_a_word_that_is_not_a_harness_gives_todays_output(self):
        for cmd, more in (("capture", ["--out", "x"]), ("hydrate", ["--workspace", "w"])):
            for word in ("banana", "sunny", "claud"):
                with self.subTest(cmd=cmd, word=word):
                    rc, out, err = invoke(cmd, word, *more)
                    self.assertEqual(rc, 2)
                    self.assertNotIn("did you mean --harness", err)
                    self.assertNotIn("is not an option", err)
                    self.assertIn("the following arguments are required: --harness", err)

    def test_no_hint_when_the_harness_is_given_or_the_word_is_a_flag_value(self):
        rc, out, err = invoke("capture", "--harness", "claude")
        self.assertEqual(rc, 2)
        self.assertNotIn("did you mean --harness", err)
        rc, out, err = invoke("capture", "--out", "claude")          # `claude` is the value of --out here, not a stray word
        self.assertEqual(rc, 2)
        self.assertNotIn("did you mean --harness", err)

    def test_the_rest_of_the_message_is_what_it_was(self):
        with_hint = invoke("capture", "claude")[2].replace("oss capture: 'claude' is not an option; did you mean --harness claude?\n", "")
        plain = invoke("capture", "banana")[2]
        self.assertEqual(with_hint, plain, "after the one hint line the output is exactly the no-hint output")

    def test_join_and_run_keep_their_own_messages(self):
        rc, out, err = invoke("join", "claude")
        self.assertIn("'claude' is not an option, the agent name goes after --agent", err)
        self.assertNotIn("did you mean --harness", err)
        rc, out, err = invoke("run", "claude", "--help")
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
