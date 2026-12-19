"""Tests for CLI subcommand vs top-level flag error reporting (GRM-29)."""
import contextlib
import io
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402


class CliFlagErrorTests(unittest.TestCase):
    def invoke(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
                if not isinstance(exc.code, int):
                    err.write(str(exc.code) + "\n")
        return rc, out.getvalue(), err.getvalue()

    def test_status_bad_flag_prints_status_usage_and_offending_flag(self):
        rc, _out, err = self.invoke("status", "--bogus")
        self.assertEqual(rc, 2)
        self.assertIn("usage: oss status", err)
        self.assertIn("--bogus", err)
        self.assertNotIn("{join,leave", err)

    def test_status_unexpected_positional_prints_status_usage(self):
        rc, _out, err = self.invoke("status", "unexpected-arg")
        self.assertEqual(rc, 2)
        self.assertIn("usage: oss status", err)
        self.assertIn("unexpected-arg", err)
        self.assertNotIn("{join,leave", err)

    def test_join_bad_flag_prints_join_usage_and_offending_flag(self):
        for argv in (
            ("join", "--bogus"),
            ("join", "--harness", "claude", "--agent", "a", "--bogus"),
            ("join", "--harness=claude", "--agent=a", "--bogus=1"),
        ):
            with self.subTest(argv=argv):
                rc, _out, err = self.invoke(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("usage: oss join", err)
                self.assertIn("--harness", err)
                self.assertIn("--agent", err)
                self.assertIn("--bogus", err)
                self.assertNotIn("{join,leave", err)

    def test_capture_bad_flag_prints_capture_usage_and_offending_flag(self):
        for argv in (
            ("capture", "--bogus"),
            ("capture", "--harness", "claude", "--out", "/tmp/out", "--bogus"),
        ):
            with self.subTest(argv=argv):
                rc, _out, err = self.invoke(*argv)
                self.assertEqual(rc, 2)
                self.assertIn("usage: oss capture", err)
                self.assertIn("--harness", err)
                self.assertIn("--out", err)
                self.assertIn("--bogus", err)
                self.assertNotIn("{join,leave", err)

    def test_bad_top_level_flag_still_prints_top_level_usage(self):
        for argv in (("--bogus",), ("--bogus", "status")):
            with self.subTest(argv=argv):
                rc, _out, err = self.invoke(*argv)
                self.assertEqual(rc, 2)
                self.assertTrue(err.startswith("oss: error: "), err)     # GRM-79: one error line plus one hint line, no usage block
                self.assertEqual(len(err.strip().splitlines()), 2, err)
                self.assertNotIn("{join,leave", err)
                self.assertNotIn("usage:", err)
                self.assertIn("--bogus", err)

    def test_unknown_subcommand_prints_top_level_usage(self):
        rc, _out, err = self.invoke("nonexistent-subcmd")
        self.assertEqual(rc, 2)
        self.assertTrue(err.startswith("oss: error: unknown command 'nonexistent-subcmd'"), err)
        self.assertIn("Run 'oss --help' for commands, or 'oss <command> --help'.", err)
        self.assertNotIn("{join,leave", err)

    def test_help_and_version_behave_normally(self):
        for argv in (("--help",), ("--version",), ("status", "--help"), ("join", "-h"), ("capture", "--help")):
            with self.subTest(argv=argv):
                rc, out, _err = self.invoke(*argv)
                self.assertEqual(rc, 0)
                self.assertTrue(out.strip())

        # --version is top-level only; on a subcommand it prints subcommand usage
        rc, _out, err = self.invoke("status", "--version")
        self.assertEqual(rc, 2)
        self.assertIn("usage: oss status", err)
        self.assertIn("--version", err)

    def test_lone_dash_v_is_version_and_other_short_flags_are_named(self):
        rc_v, out_v, err_v = self.invoke("-v")
        rc_ver, out_ver, _err_ver = self.invoke("--version")
        self.assertEqual(rc_v, 0)
        self.assertEqual(out_v, out_ver)
        self.assertTrue(out_v.strip())
        self.assertNotIn("required: cmd", err_v)
        rc_cap, out_cap, err_cap = self.invoke("-V")   # GRM-21: -V is the same as -v
        self.assertEqual((rc_cap, out_cap, err_cap), (0, out_ver, ""))
        for flag in ("-vv",):
            with self.subTest(flag=flag):
                rc, _out, err = self.invoke(flag)
                self.assertEqual(rc, 2)
                self.assertIn(flag, err)
                self.assertNotIn("required: cmd", err)
        rc, _out, err = self.invoke("-v", "status")
        self.assertEqual(rc, 2)
        self.assertIn("-v", err)
        self.assertNotIn("required: cmd", err)
        rc, _out, err = self.invoke("status", "-v")
        self.assertEqual(rc, 2)
        self.assertIn("usage: oss status", err)
        self.assertIn("-v", err)
        self.assertNotIn("required: cmd", err)

    def test_run_subcommand_still_passes_extra_flags_to_cmd_run(self):
        rc, _out, err = self.invoke("run", "claude", "--agent", "definitely-not-joined-xyz", "--model", "haiku")
        # Passed argparse cleanly and reached load_agent() inside cmd_run (exit 1, not argparse exit 2)
        self.assertEqual(rc, 1)
        self.assertIn("not joined on this machine", err)


if __name__ == "__main__":
    unittest.main()
