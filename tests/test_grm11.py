"""Tests for GRM-11: did-you-mean suggestions, aliases, case-insensitive/display-name harnesses, and flag placement hints."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402


class Grm11CliTests(unittest.TestCase):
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

    def test_no_command_exits_2_with_next_step(self):
        rc, _out, err = self.invoke()
        self.assertEqual(rc, 2)
        self.assertNotIn("{join,leave", err)
        self.assertIn("no command", err.lower())
        self.assertIn("oss --help", err)

    def test_help_subcommand_routes_topics_subcommands_and_typos(self):
        rc, out, err = self.invoke("help")
        self.assertEqual(rc, 0, err)
        self.assertIn("usage: oss", out)
        self.assertIn("help", out)
        self.assertIn("join", out)
        self.assertIn("status", out)

        rc_topic, out_topic, err_topic = self.invoke("help", "messaging")
        self.assertEqual(rc_topic, 0, err_topic)
        self.assertIn("oss_reply", out_topic)

        rc_sub, out_sub, err_sub = self.invoke("help", "status")
        self.assertEqual(rc_sub, 0, err_sub)
        self.assertIn("usage: oss status", out_sub)

        rc_bad, out_bad, err_bad = self.invoke("help", "stauts")
        self.assertEqual(rc_bad, 2)
        self.assertEqual(out_bad, "")
        self.assertIn("invalid choice", err_bad)
        self.assertIn("Did you mean 'status'", err_bad)
        self.assertIn("oss status --help", err_bad)

        rc_bad_topic, _out_bt, err_bt = self.invoke("help", "mesaging")
        self.assertEqual(rc_bad_topic, 2)
        self.assertIn("Did you mean 'messaging'", err_bt)
        self.assertIn("oss help messaging", err_bt)

    def test_aliases_only_suggest_and_never_execute_commands(self):
        with mock.patch.object(cli, "cmd_leave", side_effect=AssertionError("cmd_leave must not run")), \
             mock.patch.object(cli, "cmd_join", side_effect=AssertionError("cmd_join must not run")):
            rc_rm, _out_rm, err_rm = self.invoke("rm", "--agent", "demo")
            self.assertEqual(rc_rm, 2)
            self.assertIn("Did you mean 'leave'", err_rm)
            self.assertIn("oss leave --help", err_rm)

            rc_add, _out_add, err_add = self.invoke("add", "--harness", "claude", "--agent", "demo")
            self.assertEqual(rc_add, 2)
            self.assertIn("Did you mean 'join'", err_add)
            self.assertIn("oss join --help", err_add)

    def test_subcommand_typos_aliases_and_plurals_suggest_did_you_mean_and_next_step(self):
        cases = (
            ("stauts", "status"),
            ("diagnose", "doctor"),
            ("statuses", "status"),
            ("list", "status"),
            ("register", "join"),
            ("unistall", "uninstall"),
        )
        for bad, want in cases:
            with self.subTest(bad=bad, want=want):
                rc, _out, err = self.invoke(bad)
                self.assertEqual(rc, 2)
                self.assertIn(f"Did you mean '{want}'", err)
                self.assertIn(f"oss {want} --help", err)

        rc_unk, _out_unk, err_unk = self.invoke("totally-unknown-cmd")
        self.assertEqual(rc_unk, 2)
        self.assertIn("oss --help", err_unk)

    def test_harness_case_insensitive_and_display_names_accepted(self):
        # Verify parser accepts uppercase and display names on run, join, capture, hydrate
        for raw_name in ("Claude", "CLAUDE", "Claude Code", "claude-code", "OPENCODE", "Antigravity", "Codex CLI", "Kimi Code", "Grok"):
            with self.subTest(harness=raw_name):
                # Reaches cmd_run -> load_agent() failure (exit 1), proving argparse accepted & normalized it
                rc, _out, err = self.invoke("run", raw_name, "--agent", "definitely-not-joined-grm11")
                self.assertEqual(rc, 1, err)
                self.assertIn("not joined on this machine", err)

        # Direct unit check on normalization mapping
        parse_all = cli._harness_type(["agy", "claude", "codex", "grok", "kimi", "opencode"])
        self.assertEqual(parse_all("Claude"), "claude")
        self.assertEqual(parse_all("Claude Code"), "claude")
        self.assertEqual(parse_all("  claude-code  "), "claude")
        self.assertEqual(parse_all("OPENCODE"), "opencode")
        self.assertEqual(parse_all("Open Code"), "opencode")
        self.assertEqual(parse_all("Antigravity"), "agy")
        self.assertEqual(parse_all("Codex CLI"), "codex")
        self.assertEqual(parse_all("Kimi Code"), "kimi")
        self.assertEqual(parse_all("GROK"), "grok")

        # capture / hydrate also accept uppercase & display names
        with tempfile.TemporaryDirectory() as tmp:
            seen = []
            with mock.patch.object(cli, "cmd_hydrate", side_effect=lambda a: seen.append(a.harness) or 0):
                rc_hy, _out_hy, err_hy = self.invoke("hydrate", "--harness", "Claude Code", "--workspace", tmp)
            self.assertEqual(rc_hy, 0, err_hy)
            self.assertEqual(seen, ["claude"])

    def test_unknown_harness_gives_did_you_mean_and_choices(self):
        rc, _out, err = self.invoke("join", "--harness", "Claudee", "--agent", "demo")
        self.assertEqual(rc, 2)
        self.assertIn("Did you mean 'claude'", err)
        self.assertIn("claude", err)
        self.assertIn("opencode", err)

        rc2, _out2, err2 = self.invoke("capture", "--harness", "Antigravity", "--out", "/tmp/x")
        self.assertEqual(rc2, 2)
        self.assertIn("claude, codex", err2)

    def test_global_and_subcommand_flag_placement_hints(self):
        # Global --version after subcommand
        rc1, _out1, err1 = self.invoke("status", "--version")
        self.assertEqual(rc1, 2)
        self.assertIn("usage: oss status", err1)
        self.assertIn("--version", err1)
        self.assertIn("oss --version", err1)

        # Subcommand flag before subcommand (boolean flag)
        rc2, _out2, err2 = self.invoke("--json", "status")
        self.assertEqual(rc2, 2)
        self.assertIn("--json", err2)
        self.assertIn("oss status --json", err2)

        # Subcommand flag taking a value before subcommand
        rc3, _out3, err3 = self.invoke("--agent", "demo", "doctor")
        self.assertEqual(rc3, 2)
        self.assertIn("--agent", err3)
        self.assertIn("oss doctor --agent", err3)

        # Subcommand flag typo gets did-you-mean
        rc4, _out4, err4 = self.invoke("status", "--jsno")
        self.assertEqual(rc4, 2)
        self.assertIn("Did you mean '--json'", err4)
        self.assertIn("oss status --help", err4)

        # Global --version before subcommand still works (exit 0)
        rc5, out5, _err5 = self.invoke("--version")
        self.assertEqual(rc5, 0)
        self.assertIn("oss ", out5)


if __name__ == "__main__":
    unittest.main()
