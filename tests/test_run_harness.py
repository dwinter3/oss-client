"""GRM-28: `oss run` takes the harness as --harness (primary) or positionally (still works); conflicts and omissions are exit 2."""
import sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402


class RunHarness(Env):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.join("claude", "t-run", "--share-logs", "no", "--workspace", str(self.root / "pr"))[0], 0)

    def printed(self, *argv):
        rc, out, err = self.run_cli("run", *argv, "--agent", "t-run", "--print", "--", "--model", "haiku")
        return rc, out, err

    def test_harness_flag_form_works(self):
        rc, out, err = self.printed("--harness", "claude")
        self.assertEqual(rc, 0, err)
        self.assertIn("--model haiku", out)

    def test_positional_form_still_works_and_prints_the_same_command(self):
        rc, out, _ = self.printed("claude")
        rc2, out2, _ = self.printed("--harness", "claude")
        self.assertEqual((rc, rc2), (0, 0))
        self.assertEqual(out, out2)

    def test_both_forms_with_the_same_value_are_fine(self):
        rc, out, _ = self.printed("--harness", "claude", "claude")
        self.assertEqual(rc, 0)
        self.assertEqual(out, self.printed("claude")[1])

    def test_both_forms_with_different_values_is_exit_2(self):
        rc, _, err = self.printed("--harness", "claude", "codex")
        self.assertEqual(rc, 2)
        self.assertIn("--harness given twice (claude, codex); pass it once", err)
        self.assertIn("usage: oss run", err)

    def test_repeating_the_flag_with_different_values_is_exit_2(self):
        rc, _, err = self.printed("--harness", "claude", "--harness", "codex")
        self.assertEqual(rc, 2)
        self.assertIn("--harness given twice (claude, codex); pass it once", err)

    def test_neither_is_exit_2_with_the_documented_message(self):
        rc, _, err = self.printed()
        self.assertEqual(rc, 2)
        self.assertIn("run needs a harness: oss run --harness claude --agent NAME", err)

    def test_the_harness_is_normalised_like_the_other_commands(self):
        for value in ("Claude", "CLAUDE", " claude "):
            with self.subTest(value=value):
                rc, out, err = self.printed("--harness", value)
                self.assertEqual(rc, 0, err)
        rc, out, _ = self.printed("Claude")
        self.assertEqual(rc, 0)

    def test_a_bad_harness_suggests_the_nearest_one_and_exits_2(self):
        rc, _, err = self.printed("--harness", "claud")
        self.assertEqual(rc, 2)
        self.assertIn("Did you mean 'claude'", err)

    def test_a_harness_the_agent_was_not_joined_with_still_fails_as_before(self):
        rc, _, err = self.run_cli("run", "--harness", "codex", "--agent", "t-run", "--print")
        self.assertNotEqual(rc, 0)
        self.assertIn("joined as claude, not codex", err)

    def test_help_and_usage_show_the_flag_as_primary_and_mention_the_positional(self):
        _, out, _ = self.run_cli("run", "--help")
        usage = out.split("positional arguments")[0]
        self.assertLess(usage.index("oss run --harness HARNESS"), usage.index("oss run HARNESS"))
        self.assertIn("positional form still works", usage)
        self.assertIn("older form, still accepted", out)

    def test_everything_after_double_dash_reaches_the_harness_untouched(self):
        for lead in (("--harness", "claude"), ("claude",)):
            with self.subTest(lead=lead):
                rc, out, err = self.run_cli("run", *lead, "--agent", "t-run", "--print", "--", "codex", "--model", "haiku", "--", "x")
                self.assertEqual(rc, 0, err)
                self.assertTrue(out.split()[-5:] == ["codex", "--model", "haiku", "--", "x"], out)

    def test_join_capture_and_hydrate_still_require_the_flag(self):
        for argv in (("join", "claude", "--agent", "x"), ("capture", "claude", "--out", "/x"), ("hydrate", "claude", "--workspace", "/x")):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv)[0], 2)


if __name__ == "__main__":
    unittest.main()
