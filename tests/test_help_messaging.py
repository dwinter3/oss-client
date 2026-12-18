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
        for where in ("MCP tools", "console", "https://app.opensubspace.dev", "oss status", "oss_inbox", "[ab:<id>"):
            self.assertIn(where, out)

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


if __name__ == "__main__":
    unittest.main()
