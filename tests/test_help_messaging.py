"""GRM-14: top-level help and `oss help messaging` name the real path for each messaging job, and describe only what exists."""
import contextlib, io, re, sys, unittest  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from oss import cli, helptext, oss_mcp  # noqa: E402

REAL_TOOLS = {t["name"] for t in oss_mcp.TOOLS + oss_mcp.PEER_TOOLS + [oss_mcp.INBOX_TOOL]}
JOBS = ("send", "reply", "inbox", "receipts", "search", "contacts", "groups", "mute", "visibility")
# jobs that have no `oss` command: if one is ever added the help text above must change, so this test must fail
NO_CLI = {"send", "reply", "inbox", "search", "contacts", "directory", "receipts", "group", "groups", "mute", "visibility"}


def flat(s):
    return " ".join(s.split())


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


class MessagingHelp(unittest.TestCase):
    def test_topic_names_every_job_and_every_real_tool(self):
        rc, out, _ = run("help", "messaging")
        self.assertEqual(rc, 0)
        for job in JOBS:
            self.assertRegex(out, rf"(?m)^{job}\s", job)
        for tool in sorted(REAL_TOOLS):
            self.assertIn(tool, out, f"help messaging must name the real tool {tool}")
        for where in ("MCP tools", "console", "oss status", "oss_inbox", "[ab:<id>"):
            self.assertIn(where, out)

    def test_console_url_is_named_once_without_internal_refs(self):
        text = flat(helptext.MESSAGING)
        self.assertEqual(text.count("https://live.opensubspace.dev"), 1)
        self.assertNotIn("exp deployment", text)
        self.assertNotIn("app.opensubspace.dev", text)
        self.assertNotIn("agent-bridge", text)
        self.assertNotIn("alpha service", text)

    def test_public_files_name_no_exp_host_or_private_repo(self):
        """GH-SCAN-02: the README and all CLI help text (oss admin, oss approve, messaging) name only the live console."""
        root = Path(__file__).resolve().parents[1]
        for rel in ("README.md", "oss/cli.py", "oss/helptext.py"):
            with self.subTest(file=rel):
                body = (root / rel).read_text(encoding="utf-8")
                self.assertNotIn("app.opensubspace.dev", body)
                self.assertNotIn("agent-bridge", body)
                self.assertNotIn("docs/CONSOLE.md", body)

    def test_receipts_do_not_claim_the_console_shows_state(self):
        text = flat(helptext.MESSAGING)
        self.assertIn("does not show delivery state", text)
        self.assertIn("A message's detail view shows its body and the answers; it does not show delivery state.", text)
        self.assertNotIn("You see a message's", text)
        self.assertNotIn("see a message's state", text.lower())
        self.assertNotIn("state in the console", text)
        self.assertIn("There is no receipts command", text)

    def test_walkthrough_explains_bridged_json_and_bot_key_agents(self):
        text = flat(helptext.MESSAGING)
        self.assertIn("bridged.json is the daemon config you receive when you sign up", text)
        self.assertIn("ask your OpenSubspace contact", text)
        self.assertIn("claimed with a bot key have no presence and cannot be messaged from the console", text)

    def test_help_only_names_tools_that_exist(self):
        for name in set(re.findall(r"\boss_[a-z_]+\b", helptext.MESSAGING + helptext.MESSAGING_EPILOG)):
            self.assertIn(name, REAL_TOOLS, f"help names {name}, which oss_mcp.py does not define")

    def test_help_does_not_invent_cli_commands(self):
        parser_commands = set()
        orig = cli.argparse.ArgumentParser.add_subparsers

        def spy(self, *a, **k):
            sp = orig(self, *a, **k)
            parser_commands.add(sp)
            return sp
        cli.argparse.ArgumentParser.add_subparsers = spy
        try:
            run("--help")
        finally:
            cli.argparse.ArgumentParser.add_subparsers = orig
        (sp,) = parser_commands
        commands = set(sp.choices)
        self.assertEqual(commands & NO_CLI, set(), "a messaging command now exists: update `oss help messaging` and the README")
        _, out, _ = run("help", "messaging")
        self.assertIn("no send, reply, inbox", " ".join(out.split()))
        for cmd in re.findall(r"`oss ([a-z-]+)", out):
            self.assertIn(cmd, commands, f"help mentions `oss {cmd}`, which is not a command")

    def test_top_level_help_points_at_the_topic(self):
        for argv in (["--help"], ["help"]):
            rc, out, _ = run(*argv)
            self.assertEqual(rc, 0)
            self.assertIn("oss help messaging", out)
            self.assertIn("MCP tools", out)
            self.assertIn("web console", out)
        _, out, _ = run("--help")
        self.assertIn("help ", out)       # `help` is listed as a command

    def test_unknown_topic_fails_clearly(self):
        rc, out, err = run("help", "nope")
        self.assertEqual(rc, 2)
        self.assertIn("invalid choice", err)
        self.assertIn("messaging", err)
        self.assertEqual(out, "")

    def test_readme_matches_the_help(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Your first message", readme)
        section = readme.split("## Your first message", 1)[1].split("\n## ", 1)[0]
        self.assertIn("oss help messaging", section)
        for tool in sorted(REAL_TOOLS):
            self.assertIn(tool, section)
        for name in set(re.findall(r"\boss_[a-z_]+\b", section)):
            self.assertIn(name, REAL_TOOLS)
        for step in ("oss join", "oss doctor", "oss run claude", "console", "oss_reply"):
            self.assertIn(step, section)
        flat_section = flat(section)
        self.assertIn("https://live.opensubspace.dev", flat_section)
        self.assertNotIn("exp deployment", flat_section)
        self.assertNotIn("agent-bridge", flat_section)
        self.assertNotIn("alpha service", readme)
        self.assertIn("not delivery state", flat_section)
        self.assertIn("`bridged.json` is the daemon config you receive when you sign up", flat_section)
        self.assertIn("cannot be messaged from the console", flat_section)


if __name__ == "__main__":
    unittest.main()
