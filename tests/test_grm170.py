"""GRM-170: a newcomer's messaging guess (`oss send bob hi`, `oss inbox`, `oss reply x` ...) gets a pointer to `oss help messaging`, and every unknown-command error
names only the COMMAND token: a message body typed after it (or a whole line passed as one argument) is never echoed. The exit code is the unknown-command code (2),
unchanged. Fakes only: the CLI runs in-process, offline."""
import sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_cli import Env  # noqa: E402
from oss import cli  # noqa: E402

BODY = "SECRET-BODY-7f3a"
WORDS = sorted(cli.MESSAGING_WORDS)


class Messaging(Env):
    def run_it(self, *argv):
        rc, out, err = self.run_cli(*argv)
        return rc, out + err

    def test_the_word_list_is_the_documented_one(self):
        self.assertEqual(WORDS, sorted("send message messages mail inbox chat msg dm reply read search".split()))

    def test_every_messaging_word_names_only_the_command_points_at_help_messaging_and_never_prints_the_body(self):
        unknown = self.run_it("frobnicate")[0]
        for w in WORDS:
            for argv in ((w, "bob", BODY), (w, BODY), (w,), (w + " bob " + BODY,), (w.upper(), "bob", BODY)):
                with self.subTest(argv=argv):
                    rc, text = self.run_it(*argv)
                    self.assertEqual(rc, unknown, "the unknown-command exit code, unchanged")
                    self.assertEqual(rc, 2)
                    self.assertNotIn(BODY, text)
                    self.assertNotIn("bob", text)
                    self.assertIn(f"unknown command '{argv[0].split()[0]}'", text)
                    self.assertIn("`oss help messaging`", text)
                    self.assertIn("inside your agent session", text)
                    self.assertEqual(text.count("unknown command"), 1)
                    self.assertNotIn("Nothing close", text, "the generic line is replaced, not repeated")

    def test_a_non_messaging_unknown_command_keeps_its_text_apart_from_the_token_fix(self):
        rc, text = self.run_it("frobnicate", "bob", BODY)
        self.assertEqual(rc, 2)
        self.assertIn("unknown command 'frobnicate'. Nothing close; for example: oss status, oss doctor, or ", text)
        self.assertNotIn(BODY, text)
        self.assertNotIn("help messaging", text)
        rc, text = self.run_it("frobnicate bob " + BODY)       # a whole line as one argument
        self.assertIn("unknown command 'frobnicate'.", text)
        self.assertNotIn(BODY, text)

    def test_every_unknown_command_branch_leaves_the_body_out(self):
        for argv in (("diagnoze", BODY),            # Did you mean 'doctor'
                     ("add-agent", "bob", BODY),    # the add-agent words
                     ("ad", "bob", BODY),           # did you mean join
                     ("agent", "add", BODY + " more words"),   # agent/add with a token that is not a name
                     ("agent send " + BODY,),
                     ("admin", BODY), ("approve", BODY)):
            with self.subTest(argv=argv):
                rc, text = self.run_it(*argv)
                self.assertEqual(rc, 2)
                self.assertNotIn(BODY, text)

    def test_agent_add_still_names_a_valid_agent_name_and_no_longer_echoes_a_token_that_is_not_one(self):
        rc, text = self.run_it("agent", "add", "lane-7")
        self.assertIn("oss join --agent lane-7", text)
        rc, text = self.run_it("agent", "add", "not a name!" + BODY)
        self.assertIn("not an agent name", text)
        self.assertNotIn(BODY, text)

    def test_a_very_long_first_word_is_cut(self):
        rc, text = self.run_it("x" * 500)
        self.assertEqual(rc, 2)
        self.assertNotIn("x" * 49, text)

    def test_known_commands_are_unaffected(self):
        for argv in (("status",), ("help", "messaging")):
            rc, text = self.run_it(*argv)
            self.assertNotIn("unknown command", text)


if __name__ == "__main__":
    unittest.main()
