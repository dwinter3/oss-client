"""REF-CLI-01: pure argument checks live in oss.cli_args, with no parser and no I/O.

The strings here are the ones cli.py used to build inline. A parser walk at the end
checks that the commands which declare --json are exactly JSON_COMMANDS, so the
allowlist cannot drift from the parsers.
"""
import argparse
import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli, cli_args  # noqa: E402


COMMANDS = {"doctor", "status", "whoami", "join", "leave", "run", "capture", "update"}


def _parser():
    """The real parser: cli.main builds it inline, so capture it on the first parse."""
    got = {}
    orig = argparse.ArgumentParser.parse_known_args

    def spy(self, *a, **k):
        got.setdefault("p", self)
        return orig(self, *a, **k)

    argparse.ArgumentParser.parse_known_args = spy
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.main(["help"])
            except SystemExit:
                pass
    finally:
        argparse.ArgumentParser.parse_known_args = orig
    return got["p"]


class Names(unittest.TestCase):
    def test_one_surrounding_pair_of_curly_quotes_is_stripped(self):
        self.assertEqual(cli_args.clean_agent_name("\u201csunny\u201d"), "sunny")
        self.assertEqual(cli_args.clean_agent_name("\u2018sunny\u2019"), "sunny")

    def test_an_interior_curly_quote_is_named(self):
        with self.assertRaises(cli_args.ArgProblem) as caught:
            cli_args.clean_agent_name("a\u201cb")
        text = str(caught.exception)
        self.assertIn("U+201C", text)
        self.assertIn("QUOTATION MARK", text)
        self.assertIn("position 2", text)

    def test_plain_ascii_quotes_inside_a_name_stay(self):
        self.assertEqual(cli_args.clean_agent_name('a"b'), 'a"b')
        self.assertEqual(cli_args.clean_agent_name("a'b"), "a'b")

    def test_en_dash_and_em_dash_are_named_and_a_hyphen_stays(self):
        self.assertEqual(cli_args.clean_agent_name("a-b"), "a-b")
        for raw, code, nm in (("a\u2013b", "U+2013", "EN DASH"), ("a\u2014b", "U+2014", "EM DASH")):
            with self.subTest(raw=raw):
                with self.assertRaises(cli_args.ArgProblem) as caught:
                    cli_args.clean_agent_name(raw)
                text = str(caught.exception)
                self.assertIn(code, text)
                self.assertIn(nm, text)
                self.assertIn("hyphen-minus - (U+002D)", text)

    def test_an_empty_agent_value_is_named(self):
        with self.assertRaises(cli_args.ArgProblem) as caught:
            cli_args.agent_name("   ")
        self.assertEqual(str(caught.exception), "--agent needs a name (got an empty value)")

    def test_placeholder_keys_unwrap_one_pair_and_leave_real_names(self):
        self.assertEqual(cli_args.placeholder_key("agent_name"), "agent_name")
        self.assertEqual(cli_args.placeholder_key("<name>"), "name")
        self.assertEqual(cli_args.placeholder_key("{ ChangeMe }"), "changeme")
        self.assertEqual(cli_args.placeholder_key("YOUR-AGENT"), "your-agent")
        self.assertIsNone(cli_args.placeholder_key("sunny-name-bot"))
        self.assertIsNone(cli_args.placeholder_key("lane-7"))

    def test_placeholder_message_is_the_old_sentence(self):
        self.assertEqual(
            cli_args.placeholder_message("agent_name", "agent_name"),
            "oss: --agent 'agent_name' is a reserved placeholder name (agent_name). "
            "Pick a specific name for this agent, for example lane-7 or review-bot.",
        )

    def test_name_shape_matches_the_old_sentence(self):
        self.assertIsNone(cli_args.name_shape_message("lane-7"))
        self.assertEqual(cli_args.name_shape_message("BadName"), cli_args.NAME_SHAPE)
        self.assertIn("2-48 chars", cli_args.NAME_SHAPE)


class Flags(unittest.TestCase):
    def test_a_unicode_dash_flag_becomes_two_hyphens(self):
        self.assertEqual(cli_args.unicode_dash_flag(["\u2014agent"]), ("\u2014agent", "--agent"))
        self.assertIsNone(cli_args.unicode_dash_flag(["--", "\u2014agent"]))
        text = cli_args.unicode_dash_message("\u2014agent", "--agent")
        self.assertIn("Did you mean --agent?", text)
        self.assertIn("U+2014", text)
        self.assertIn("EM DASH", text)

    def test_unknown_flags_stop_at_a_double_dash_and_skip_a_value(self):
        known = {"--agent", "--json"}
        takes = {"--agent"}
        self.assertEqual(cli_args.unknown_flags(["--bogus", "--agent", "sunny"], known, takes), ["--bogus"])
        self.assertEqual(cli_args.unknown_flags(["--agent", "sunny", "--", "--bogus"], known, takes), [])
        self.assertEqual(cli_args.unknown_flags(["--nope=1"], known, takes), ["--nope=1"])

    def test_a_close_flag_is_named(self):
        text = cli_args.flag_error_msg(["--agen"], ["--agent", "--help"], cmd="doctor")
        self.assertIn("unrecognized arguments: --agen", text)
        self.assertIn("Did you mean '--agent'?", text)
        self.assertIn("oss doctor --help", text)

    def test_a_top_level_flag_on_a_subcommand_is_named(self):
        text = cli_args.flag_error_msg(["--version"], ["--agent"], cmd="doctor", top_options=["--version"])
        self.assertIn("'--version' is a top-level flag", text)


class JsonAndHints(unittest.TestCase):
    def test_json_is_accepted_only_on_the_allowlist(self):
        for cmd in ("doctor", "status", "whoami"):
            self.assertIsNone(cli_args.json_rejection(cmd, ["--json"]))
        for cmd, tokens in (("run", ["--json"]), ("leave", ["--json=1"]), ("join", ["--agent", "a", "--json"])):
            self.assertEqual(cli_args.json_rejection(cmd, tokens), cli_args.JSON_ONLY)
        self.assertIsNone(cli_args.json_rejection("run", ["--agent", "a"]))
        self.assertEqual(cli_args.JSON_COMMANDS, frozenset({"doctor", "status", "whoami"}))
        self.assertEqual(cli_args.JSON_ONLY, "--json is supported only by doctor, status and whoami")

    def test_handoff_hint_and_join_words(self):
        self.assertEqual(
            cli_args.command_hint("HANDOFF"),
            "`oss capture` reads a harness's history into files, and `oss push` then uploads them to your scope",
        )
        self.assertIsNone(cli_args.command_hint("doctor"))
        self.assertTrue(cli_args.is_join_word("agent"))
        self.assertTrue(cli_args.is_join_word("ADD"))
        self.assertFalse(cli_args.is_join_word("doctor"))
        self.assertEqual(cli_args.suggest_command("diagnose", COMMANDS), "doctor")
        self.assertEqual(cli_args.suggest_command("statuses", COMMANDS), "status")

    def test_agent_is_not_a_command(self):
        bare = cli_args.agent_command_hint(["agent"], 0)
        self.assertIn("Did you mean 'join'?", bare)
        self.assertIn(cli_args.JOIN_EXAMPLE, bare)
        self.assertNotIn("not an agent name", bare)
        named = cli_args.agent_command_hint(["agent", "add", "lane-7"], 0)
        self.assertIn("oss join --agent lane-7", named)
        self.assertNotIn("not an agent name", named)
        bad = cli_args.agent_command_hint(["agent", "add", "\u65e5\u672c\u8a9e"], 0)
        self.assertNotIn("\u65e5\u672c\u8a9e", bad, "GRM-170: a token that is not a name is not echoed")
        self.assertIn("not an agent name", bad)

    def test_parsers_with_json_are_exactly_the_allowlist(self):
        parser = _parser()
        sub = next(act for act in parser._actions if isinstance(act, argparse._SubParsersAction))
        found = set()
        for name, sp in sub.choices.items():
            opts = {opt for act in sp._actions for opt in act.option_strings}
            if "--json" in opts:
                found.add(name)
        self.assertEqual(found, set(cli_args.JSON_COMMANDS))


if __name__ == "__main__":
    unittest.main()
