"""GRM-19 and GRM-44: admin and approve are not commands, and `oss agent` points at join."""
import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT))
from oss import cli  # noqa: E402
from test_cli import Env  # noqa: E402

HINT = "Run 'oss --help' for commands, or 'oss <command> --help'."


class AdminAndApprovePointerTests(unittest.TestCase):
    def invoke(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
                if not isinstance(exc.code, int) and exc.code:
                    err.write(str(exc.code) + "\n")
        return rc, out.getvalue(), err.getvalue()

    def test_oss_admin_points_at_the_registry_and_the_live_console(self):
        for argv in (("admin",), ("admin", "--help"), ("admin", "ent_123")):
            with self.subTest(argv=argv):
                rc, out, err = self.invoke(*argv)
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("there is no `oss admin` command", err)
                self.assertIn("ent_...", err)
                self.assertIn("/v1/enterprises", err)
                self.assertIn("https://live.opensubspace.dev", err)
                self.assertNotIn("app.opensubspace.dev", err)   # GH-SCAN-02: no exp host in public help
                self.assertNotIn("agent-bridge", err)
                self.assertIn(HINT, err)
                self.assertNotIn("invalid choice", err)
                self.assertNotIn("`oss admin ", err)

    def test_oss_approve_points_at_the_registry_and_the_launch_dialog(self):
        for argv in (("approve",), ("approve", "req_1")):
            with self.subTest(argv=argv):
                rc, out, err = self.invoke(*argv)
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("there is no `oss approve` command", err)
                self.assertIn("POST /v1/enterprises/{ent}/requests/{hum}", err)
                self.assertIn("POST /v1/scopes/{root}/links", err)
                self.assertIn("managed-settings.json", err)
                self.assertIn("allowedChannelPlugins", err)
                self.assertIn(HINT, err)
                self.assertNotIn("invalid choice", err)

    def test_oss_agent_add_points_at_join_agent(self):
        rc, out, err = self.invoke("agent", "add", "日本語")
        self.assertEqual((rc, out), (2, ""))
        self.assertNotIn("日本語", err)                                   # GRM-170: a token that is not a name is not echoed
        self.assertIn("not an agent name", err)
        self.assertIn("a-z 0-9 _ -", err)
        self.assertIn(HINT, err)
        self.assertNotIn("invalid choice", err)
        rc, out, err = self.invoke("agent", "add", "lane-7")
        self.assertEqual(rc, 2)
        self.assertIn("oss join --agent lane-7", err)
        self.assertNotIn("not an agent name", err)

    def test_other_unknown_command_keeps_the_current_wording(self):
        rc, out, err = self.invoke("nonexistent-command")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("unknown command 'nonexistent-command'", err)
        self.assertIn(HINT, err)

    def test_cli_help_documents_admin_and_approval_paths(self):
        rc_top, out_top, _ = self.invoke("--help")
        self.assertEqual(rc_top, 0)
        flat_top = " ".join(out_top.split())
        self.assertIn("Administration and approvals", flat_top)
        self.assertIn("/v1/enterprises", flat_top)
        self.assertIn("https://live.opensubspace.dev", flat_top)
        self.assertIn("there is no `oss admin` or `oss approve` command", flat_top)

        for cmd in ("push", "pull"):
            with self.subTest(cmd=cmd):
                rc, out, _ = self.invoke(cmd, "--help")
                self.assertEqual(rc, 0)
                self.assertIn("team_..., ent_... or grp_...", out)
                self.assertIn("registry API or web console", " ".join(out.split()))

        rc_run, out_run, _ = self.invoke("run", "--help")
        self.assertEqual(rc_run, 0)
        self.assertIn("managed-settings.json", " ".join(out_run.split()))
        self.assertIn("allowedChannelPlugins", out_run)

    def test_readme_documents_admin_and_approval_surfaces(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Administration and approvals", readme)
        self.assertIn("https://live.opensubspace.dev", readme)
        self.assertNotIn("app.opensubspace.dev", readme)   # GH-SCAN-02: no exp host or private repo in the README
        self.assertNotIn("agent-bridge", readme)
        self.assertIn("POST /v1/enterprises/{ent}/requests/{hum}", readme)
        self.assertIn("POST`/`DELETE /v1/scopes/{root}/links", readme)
        self.assertIn("managed-settings.json", readme)
        self.assertIn("allowedChannelPlugins", readme)
        self.assertIn("there are no `oss admin` or `oss approve` commands", readme)


class RunConfirmationPointerTests(Env):
    def test_run_claude_confirmation_names_managed_settings_path(self):
        self.assertEqual(
            self.join("claude", "t-conf", "--workspace", str(self.root / "wsc"), "--share-logs", "no")[0],
            0,
        )
        with mock.patch("oss.harness.claude.managed_allowlisted", return_value=False):
            rc, _out, err = self.run_cli("run", "claude", "--agent", "t-conf", "--print")
        self.assertEqual(rc, 0, err)
        self.assertIn("confirm yourself", err)
        self.assertIn("managed-settings.json", err)
        self.assertIn("allowedChannelPlugins", err)


if __name__ == "__main__":
    unittest.main()
