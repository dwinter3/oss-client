"""GRM-20: support line in help, and `oss doctor --report` (redacted, exit codes)."""
import os, re, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import helptext, report  # noqa: E402
from test_cli import Env  # noqa: E402

TOKENS = ("sk-ant-api03-AbCdEfGhIjKlMnOpQrStUv", "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", "Bearer abcdefghijklmnop1234567890",
          "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc")


class SupportLine(Env):
    def test_top_level_and_doctor_help_carry_the_support_line(self):
        for argv in (("--help",), ("doctor", "--help")):
            _, out, _ = self.run_cli(*argv)
            text = " ".join(out.split())
            self.assertIn("Help and bug reports: https://github.com/dwinter3/oss-client/issues", text, argv)
            self.assertIn("oss doctor --report", text)
        self.assertIn("--report", self.run_cli("doctor", "--help")[1])

    def test_support_line_invents_no_address_and_names_nothing_private(self):
        urls = re.findall(r"https?://\S+", helptext.SUPPORT)
        self.assertEqual(urls, ["https://github.com/dwinter3/oss-client/issues."])
        self.assertNotRegex(helptext.SUPPORT, r"@|agent-bridge|alpha|mailto")
        for known in ("--repo dwinter3/oss-client",):     # the same public repo the installer and README already use
            self.assertIn("dwinter3/oss-client", (Path(__file__).resolve().parents[1] / "README.md").read_text() + known)


class Scrub(unittest.TestCase):
    def test_home_and_absolute_paths_urls_emails_and_secrets_are_redacted(self):
        home = os.path.expanduser("~")
        raw = (f"{home}/.oss/agents/x/token /var/folders/ab/cd/T/x.sock http://127.0.0.1:9/v1/x?k=1 me@example.com "
               + " ".join(TOKENS) + f" token=Zq8Xk2Lm9Pw4Rt7Vb3Nc5Hy1 C:\\Users\\bob\\x")
        out = report.scrub(raw)
        self.assertNotIn(home, out)
        self.assertIn("~/.oss/agents/x/token", out)
        for bad in ("/var/folders", "127.0.0.1", "example.com", "bob", *TOKENS, "Zq8Xk2Lm9Pw4Rt7V"):
            self.assertNotIn(bad, out)
        for good in ("<path>", "<url>", "<email>"):
            self.assertIn(good, out)

    def test_plain_text_is_left_alone(self):
        self.assertEqual(report.scrub("daemon socket: FileNotFoundError; start the daemon"), "daemon socket: FileNotFoundError; start the daemon")
        self.assertEqual(report.scrub("claude 2.1.3 (Claude Code)"), "claude 2.1.3 (Claude Code)")


class Report(Env):
    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: os.environ.pop("HOME_SENTINEL", None))

    def test_zero_agents_is_exit_0_and_says_so(self):
        rc, out, err = self.run_cli("doctor", "--report")
        self.assertEqual(rc, 0, err)
        self.assertIn("agents joined: 0", out)
        self.assertIn("daemon reachable: not checked (no agents joined)", out)
        self.assertIn("last error: none", out)
        self.assertIn("result: healthy", out)
        for key in ("oss:", "python:", "os:", "harnesses on PATH:", "  claude: found (", "  opencode: found ("):
            self.assertIn(key, out)

    def test_missing_daemon_is_nonzero_and_named_as_the_last_error(self):
        self.assertEqual(self.join("opencode", "t-d", "--session", "s", "--share-logs", "no", "--workspace", str(self.root / "p"))[0], 0)
        self.srv.close()
        rc, out, _ = self.run_cli("doctor", "--report")
        self.assertEqual(rc, 1)
        self.assertIn("agents joined: 1", out)
        self.assertIn("daemon reachable: no", out)
        self.assertIn("last error: agent 1, daemon socket:", out)
        self.assertRegex(out, r"result: \d+ check\(s\) failed")

    def test_running_daemon_reports_yes_and_matches_plain_doctor_exit_code(self):
        self.assertEqual(self.join("opencode", "t-ok", "--session", "s", "--share-logs", "no", "--workspace", str(self.root / "p"))[0], 0)
        rc, out, _ = self.run_cli("doctor", "--report")
        plain_rc = self.run_cli("doctor")[0]
        self.assertEqual(rc, plain_rc)
        self.assertIn("daemon reachable: yes", out)
        self.assertIn("agents joined: 1", out)

    def test_output_has_no_home_path_no_agent_dir_no_token_and_no_names(self):
        self.assertEqual(self.join("opencode", "t-leak", "--session", "s", "--share-logs", "no", "--workspace", str(self.root / "p"))[0], 0)
        (self.root / "hubkey").write_text(TOKENS[0])
        for argv in (("doctor", "--report"),):
            rc, out, err = self.run_cli(*argv)
            blob = out + err
            for forbidden in (str(Path.home()), str(self.root), str(self.uhome), str(self.ossh), self.tmp.name, TOKENS[0], "t-leak", "127.0.0.1"):
                self.assertNotIn(forbidden, blob)
            self.assertNotRegex(blob, r"(?<![\w<~])/(?:Users|home|private|var|tmp)/")
            self.assertNotRegex(blob, r"sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|eyJ[A-Za-z0-9_-]{8,}\.")

    def test_injected_failure_details_are_scrubbed(self):
        detail = f"{os.path.expanduser('~')}/x/token mode 644; {TOKENS[1]} at /opt/secret/dir https://h.example/p"
        checks = lambda n: [("token file", False, detail), ("shim symlink", True, "/usr/bin/x")]   # noqa: E731
        with mock.patch.object(report, "_agents", return_value=["a-secret-name"]):
            lines, rc = report.build(checks)
        blob = "\n".join(lines)
        self.assertEqual(rc, 1)
        self.assertIn("last error: agent 1, token file: ~/x/token mode 644;", blob)
        for bad in (TOKENS[1], "/opt/secret", "h.example", "a-secret-name", os.path.expanduser("~") + "/"):
            self.assertNotIn(bad, blob)

    def test_report_is_read_only(self):
        snap = lambda: sorted(str(p) for p in self.root.rglob("*") if p.name != "calls.log")   # the fake harness binaries log their own --version calls
        before = snap()
        self.run_cli("doctor", "--report")
        self.assertEqual(snap(), before)


if __name__ == "__main__":
    unittest.main()
