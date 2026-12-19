"""GRM-12 / GRM-25: paste damage in --agent (curly quotes, Unicode dashes, invisible spaces) and in leading flags."""
import contextlib, io, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402


def invoke(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
            if not isinstance(e.code, int) and e.code:
                err.write(str(e.code) + "\n")
    return rc, out.getvalue(), err.getvalue()


class Names(unittest.TestCase):
    def test_one_surrounding_pair_of_quotes_is_stripped(self):
        for raw in ("\u201csunny\u201d", "\u2018sunny\u2019", "\u201esunny\u201c", "\u00absunny\u00bb", '"sunny"', "'sunny'", "\u201csunny\""):
            with self.subTest(raw=raw):
                self.assertEqual(cli.clean_agent_name(raw), "sunny")
                self.assertEqual(cli._agent_name(raw), "sunny")

    def test_join_dry_run_accepts_a_quoted_name_past_the_name_rule(self):
        rc, out, err = invoke("join", "--harness", "claude", "--agent", "\u201csunny\u201d", "--dry-run")
        self.assertNotIn("2-48 chars", err)
        self.assertNotIn("U+", err)
        self.assertNotIn("invalid", err)

    def test_plain_names_are_unchanged(self):
        for n in ("sunny", "lane-7", "a_b", "x1"):
            self.assertEqual(cli._agent_name(n), n)

    def test_inside_a_name_each_bad_character_is_named_with_its_code(self):
        cases = (("a\u2014b", "U+2014", "EM DASH"), ("a\u2013b", "U+2013", "EN DASH"), ("a\u2212b", "U+2212", "MINUS"),
                 ("a\u2011b", "U+2011", "HYPHEN"), ("a\u00a0b", "U+00A0", "NO-BREAK SPACE"), ("a\u200bb", "U+200B", "ZERO WIDTH SPACE"),
                 ("a\u201cb", "U+201C", "QUOTATION MARK"))
        for raw, code, nm in cases:
            for argv in (("join", "--harness", "claude", "--agent", raw), ("doctor", "--agent", raw), ("run", "claude", "--agent", raw)):
                with self.subTest(raw=raw, cmd=argv[0]):
                    rc, _, err = invoke(*argv)
                    self.assertEqual(rc, 2)
                    self.assertIn(code, err)
                    self.assertIn(nm, err)
                    self.assertIn("position 2", err)
        _, _, err = invoke("doctor", "--agent", "a\u2014b")
        self.assertIn("hyphen-minus - (U+002D)", err)

    def test_a_dash_is_never_silently_rewritten(self):
        # a-b stays itself and a<en dash>b is refused, so the two can never name the same agent
        self.assertEqual(cli._agent_name("a-b"), "a-b")
        with self.assertRaises(Exception):
            cli._agent_name("a\u2013b")

    def test_nbsp_at_the_edge_is_refused_too(self):
        rc, _, err = invoke("doctor", "--agent", "sunny\u00a0")
        self.assertEqual(rc, 2)
        self.assertIn("U+00A0", err)


class Flags(unittest.TestCase):
    def test_unicode_dash_flags_get_a_did_you_mean(self):
        for tok, want in (("\u2014agent", "--agent"), ("\u2013harness", "--harness"), ("\u2014\u2014agent", "--agent"),
                          ("\u2014agent=sunny", "--agent")):
            with self.subTest(tok=tok):
                rc, _, err = invoke("join", tok, "x") if False else invoke("doctor", tok, "sunny")
                self.assertEqual(rc, 2)
                self.assertIn(f"Did you mean {want}?", err)
                self.assertIn("U+", err)
                self.assertNotIn("unknown command", err)

    def test_leading_flag_position_is_caught_before_the_command_lookup(self):
        rc, _, err = invoke("\u2014version")
        self.assertEqual(rc, 2)
        self.assertIn("Did you mean --version?", err)

    def test_ordinary_flags_and_values_are_untouched(self):
        self.assertEqual(invoke("-v")[0], 0)
        rc, _, err = invoke("doctor", "--agent", "sunny")
        self.assertNotIn("Did you mean", err)
        rc, _, err = invoke("doctor", "--bogus")
        self.assertIn("--bogus", err)
        self.assertNotIn("U+", err)


if __name__ == "__main__":
    unittest.main()
