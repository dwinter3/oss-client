"""Placeholder agent names are refused at join, doctor and run (GRM-36)."""
import contextlib
import io
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402


def invoke(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
            if not isinstance(exc.code, int):
                err.write(str(exc.code) + "\n")
    return rc, out.getvalue(), err.getvalue()


class PlaceholderNameTests(unittest.TestCase):
    PLACEHOLDERS = (
        "agent_name", "your-agent", "<name>", "{name}", "example", "my-agent", "changeme", "name",
        "AGENT_NAME", "Your-Agent", "<NAME>", "{ ChangeMe }", "  <your-agent>  ",
    )

    def test_helper_names_the_placeholder_and_shows_an_example(self):
        for name in self.PLACEHOLDERS:
            with self.subTest(name=name):
                with self.assertRaises(SystemExit) as caught:
                    cli.reject_placeholder_name(name)
                text = str(caught.exception)
                self.assertIn("placeholder", text)
                self.assertIn("lane-7", text)
                self.assertIn(name.strip().strip("<>{}").strip().casefold(), text)

    def test_real_names_that_contain_those_words_pass(self):
        for name in ("sunny-name-bot", "my_agent", "agent-name", "example-bot", "names"):
            with self.subTest(name=name):
                self.assertIsNone(cli.reject_placeholder_name(name))
                self.assertTrue(cli.NAME_RE.match(name))

    def test_shape_rule_still_rejects_uppercase_that_is_not_a_placeholder(self):
        with self.assertRaises(SystemExit) as caught:
            cli.main(["join", "--harness", "claude", "--agent", "BadName"])
        self.assertIn("2-48 chars", str(caught.exception))
        self.assertNotIn("placeholder", str(caught.exception))

    def test_join_doctor_and_run_reject_placeholders(self):
        cases = (
            ("join", "--harness", "claude", "--agent", "agent_name"),
            ("join", "--harness", "claude", "--agent", "<name>"),
            ("doctor", "--agent", "{example}"),
            ("doctor", "--agent", "MY-AGENT", "--json"),
            ("run", "claude", "--agent", "changeme"),
            ("run", "claude", "--agent", "YOUR-AGENT"),
        )
        for argv in cases:
            with self.subTest(argv=argv):
                rc, _out, err = invoke(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("placeholder", err)
                self.assertIn("lane-7", err)
                self.assertNotIn("not joined", err)
                self.assertNotIn("2-48 chars", err)

    def test_run_and_doctor_still_accept_a_real_name_that_contains_name(self):
        rc, out, err = invoke("run", "claude", "--agent", "sunny-name-bot")
        self.assertEqual(rc, 1)
        self.assertIn("not joined", err)
        self.assertNotIn("placeholder", err)
        rc, out, err = invoke("doctor", "--agent", "sunny-name-bot")
        self.assertEqual(rc, 1)
        self.assertIn("no agent.json", out)
        self.assertNotIn("placeholder", out + err)


if __name__ == "__main__":
    unittest.main()
