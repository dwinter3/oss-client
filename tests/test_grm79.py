"""GRM-79 / GRM-30 / GRM-34 / GRM-77 / GRM-24: one-line top-level errors with a hint, a join error that names both flags and an
example, `oss agent add` pointing at join, and `oss leave --all`."""
import contextlib, io, os, sys, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli, paths  # noqa: E402
from test_cli import Env  # noqa: E402

HINT = "Run 'oss --help' for commands, or 'oss <command> --help'."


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


class TopLevel(unittest.TestCase):
    def test_a_bad_command_is_one_error_line_plus_the_hint_and_no_brace_list(self):
        for argv in (("bogus",), ("nonexistent-subcmd", "x"), ("--bogus",)):
            with self.subTest(argv=argv):
                rc, out, err = invoke(*argv)
                self.assertEqual((rc, out), (2, ""))
                lines = err.rstrip("\n").split("\n")
                self.assertEqual(len(lines), 2, err)
                self.assertTrue(lines[0].startswith("oss: error: "))
                self.assertEqual(lines[1], HINT)
                self.assertNotIn("{", err)
                self.assertNotIn("usage:", err)

    def test_top_level_usage_uses_a_short_metavar(self):
        _, out, _ = invoke("--help")
        self.assertIn("usage: oss [-h] [--version] COMMAND ...", out)
        self.assertNotIn("{help,join", out)

    def test_did_you_mean_is_unchanged(self):
        for bad, want in (("doctro", "doctor"), ("stauts", "status"), ("diagnose", "doctor")):
            with self.subTest(bad=bad):
                rc, _, err = invoke(bad)
                self.assertEqual(rc, 2)
                self.assertIn(f"Did you mean '{want}'?", err)
                self.assertIn(f"oss {want} --help", err)
                self.assertIn(HINT, err)

    def test_the_dash_hint_still_works_and_gets_the_hint_line(self):
        rc, _, err = invoke("\u2014agent")
        self.assertEqual(rc, 2)
        self.assertIn("Did you mean --agent?", err)
        self.assertIn(HINT, err)

    def test_subcommand_errors_keep_their_own_short_usage(self):
        rc, _, err = invoke("status", "--bogus")
        self.assertEqual(rc, 2)
        self.assertIn("usage: oss status", err)
        self.assertNotIn("{", err)


class JoinWords(unittest.TestCase):
    def test_join_without_flags_names_both_and_gives_an_example(self):
        rc, _, err = invoke("join")
        self.assertEqual(rc, 2)
        self.assertIn("--harness and --agent", err)
        self.assertIn("missing: --harness, --agent", err)
        self.assertIn("oss join --harness claude --agent sunny", err)
        self.assertIn("usage: oss join --harness HARNESS --agent NAME [options]", err)
        self.assertNotIn("--session SESSION", err)       # the short usage line, not the 5-line one

    def test_a_positional_name_is_called_out(self):
        rc, _, err = invoke("join", "sunny")
        self.assertEqual(rc, 2)
        self.assertIn("'sunny' is not an option, the agent name goes after --agent", err)
        self.assertIn("--harness and --agent", err)

    def test_one_missing_flag_is_named_alone(self):
        rc, _, err = invoke("join", "--harness", "claude")
        self.assertEqual(rc, 2)
        self.assertIn("missing: --agent", err)
        self.assertNotIn("missing: --harness", err)

    def test_the_example_name_is_not_a_reserved_placeholder(self):
        # OC-PLACEHOLDER-EXAMPLE-01: the example used to be my-agent-name, which was NOT reserved, so a verbatim copy registered it; it is reserved now and the
        # example is a real name, so copying the example still works (see tests/test_placeholder_example.py)
        self.assertIsNone(cli.reject_placeholder_name("sunny"))

    def test_agent_add_and_add_point_at_join(self):
        for argv in (("agent", "add", "sunny"), ("add",), ("new", "sunny"), ("register",)):
            with self.subTest(argv=argv):
                rc, _, err = invoke(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("Did you mean 'join'?", err)
                self.assertIn("oss join --harness HARNESS --agent NAME", err)
                self.assertIn("oss join --harness claude --agent sunny", err)
                self.assertIn(HINT, err)
                self.assertNotIn("status", err)       # no unrelated fuzzy suggestion

    def test_other_commands_do_not_get_the_join_example(self):
        self.assertNotIn("sunny", invoke("doctro")[2])


class LeaveAll(Env):
    def join_two(self):
        for n, ws in (("t-a", "pa"), ("t-b", "pb")):
            self.assertEqual(self.join("opencode", n, "--share-logs", "no", "--session", "s", "--workspace", str(self.root / ws))[0], 0)

    def names(self):
        return sorted(p.parent.name for p in (paths.home() / "agents").glob("*/agent.json"))

    def test_zero_agents_is_a_no_op_exit_0(self):
        rc, out, err = self.run_cli("leave", "--all")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("no agents joined", out)

    def test_two_agents_are_removed_with_yes(self):
        self.join_two()
        rc, out, err = self.run_cli("leave", "--all", "--yes")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("2 of 2 removed", out)
        self.assertEqual(self.names(), [])
        self.assertEqual(self.run_cli("leave", "--all", "--yes")[0], 0)      # idempotent

    def test_one_failing_agent_is_partial_failure_exit_1_and_the_rest_still_go(self):
        self.join_two()
        real = cli.cmd_leave
        def flaky(a):
            if a.agent == "t-a":
                raise SystemExit("boom")
            return real(a)
        with mock.patch.object(cli, "cmd_leave", flaky):
            rc, out, err = self.run_cli("leave", "--all", "--yes")
        self.assertEqual(rc, 1)
        self.assertIn("1 of 2 removed", out)
        self.assertIn("failed: t-a", out)
        self.assertIn("could not remove t-a", err)
        self.assertEqual(self.names(), ["t-a"])

    def test_confirmation_without_yes(self):
        self.join_two()
        rc, out, err = self.run_cli("leave", "--all")                       # no terminal
        self.assertEqual(rc, 2)
        self.assertIn("pass --yes", err)
        self.assertIn("t-a, t-b", out)
        self.assertEqual(self.names(), ["t-a", "t-b"])
        with mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: True)), mock.patch("builtins.input", return_value="n"):
            rc, out, _ = self.run_cli("leave", "--all")
        self.assertEqual(rc, 1)
        self.assertIn("cancelled", out)
        self.assertEqual(self.names(), ["t-a", "t-b"])
        with mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: True)), mock.patch("builtins.input", return_value="yes"):
            rc, _, err = self.run_cli("leave", "--all")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.names(), [])

    def test_agent_and_all_together_or_neither_is_a_usage_error(self):
        self.assertEqual(self.run_cli("leave", "--all", "--agent", "t-a")[0], 2)
        rc, _, err = self.run_cli("leave")
        self.assertEqual(rc, 2)
        self.assertIn("--agent NAME, or use --all", err)

    def test_help_shows_leave_all(self):
        _, out, _ = self.run_cli("leave", "--help")
        flat = " ".join(out.split())
        self.assertIn("--all", flat)
        self.assertIn("--yes", flat)
        _, top, _ = self.run_cli("--help")
        self.assertIn("--all [--yes] for every agent", " ".join(top.split()))

    def test_single_agent_leave_is_unchanged(self):
        self.join_two()
        rc, out, _ = self.run_cli("leave", "--agent", "t-a")
        self.assertEqual(rc, 0)
        self.assertEqual(self.names(), ["t-b"])


if __name__ == "__main__":
    unittest.main()
