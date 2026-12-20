"""OC-PLACEHOLDER-EXAMPLE-01: every `--agent <value>` the CLI prints or the docs show is either a reserved placeholder (so copying it is refused, exit 2) or a real
demo name on a small allow-list (so copying it works), and the advice in the placeholder message is never itself reserved. Fakes only."""
import json, re, sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_cli import Env  # noqa: E402
from oss import cli, cli_args  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DEMO_NAMES = {"sunny", "agy", "other", "lane-7", "review-bot"}          # real names the docs and CLI use as examples; copying one registers it, on purpose
PROSE = {"must", "needs", "has", "is", "and", "value", "missing", "the", "a", "to", "for", "or", "in", "of", "as", "on", "with", "not"}   # words after "--agent" in sentences, not names
AGENT_ARG = re.compile(r"--agent[ =]+([^\s`'\"|,)\]\[;]+)")


def example_values():
    """{(file, value)} for every --agent value in oss/*.py, README.md and docs/*.md."""
    found = set()
    for path in sorted([*ROOT.glob("oss/*.py"), ROOT / "README.md", *ROOT.glob("docs/*.md")]):
        for m in AGENT_ARG.finditer(path.read_text(encoding="utf-8")):
            v = m.group(1).rstrip(".:")
            if v and not v.startswith(("-", "$", "%", "(")) and "[" not in v:
                found.add((str(path.relative_to(ROOT)), v))
    return found


class Examples(unittest.TestCase):
    def test_every_example_value_is_reserved_or_an_allowed_demo_name(self):
        found = example_values()
        self.assertGreater(len(found), 20)
        bad = sorted((f, v) for f, v in found
                     if re.fullmatch(r"[a-z0-9][a-z0-9_-]+", v) and v not in DEMO_NAMES and v not in PROSE and cli_args.placeholder_key(v) is None)
        self.assertEqual(bad, [], "an example name that is neither reserved nor an allowed demo name would be registered by a copy-paste: reserve it or allow-list it")

    def test_the_scan_sees_the_cli_own_example(self):
        values = {v for _, v in example_values()}
        self.assertIn(cli_args.JOIN_EXAMPLE.rsplit(" ", 1)[1], values)
        self.assertTrue({"NAME", "sunny"} <= values or {"NAME"} <= values)

    def test_the_two_long_forms_are_reserved_exactly_and_real_names_containing_them_pass(self):
        for name in ("my-agent-name", "your-agent-name", "My-Agent-Name", "<your-agent-name>", "{my-agent-name}"):
            self.assertIsNotNone(cli_args.placeholder_key(name), name)
        for name in ("my-agent-name-2", "sunny-my-agent-name", "your-agent-names", "agent-name", "my-agent-nam"):
            self.assertIsNone(cli_args.placeholder_key(name), name)

    def test_the_cli_examples_and_the_messages_own_advice_are_not_reserved(self):
        example_name = cli_args.JOIN_EXAMPLE.rsplit(" ", 1)[1]
        self.assertIsNone(cli_args.placeholder_key(example_name), "the example the CLI prints must be copyable")
        msg = cli_args.placeholder_message("my-agent-name", "my-agent-name")
        for advice in ("lane-7", "review-bot"):
            self.assertIn(advice, msg)
            self.assertIsNone(cli_args.placeholder_key(advice), advice)
        for v in DEMO_NAMES:
            self.assertIsNone(cli_args.placeholder_key(v), v)
        for text in (cli.JOIN_EXAMPLE, *cli._EXAMPLES.values()):
            for m in AGENT_ARG.finditer(text):
                v = m.group(1)
                self.assertTrue(cli_args.placeholder_key(v) or v in DEMO_NAMES or v.isupper(), (text, v))


class Cli(Env):
    def test_join_dry_run_refuses_each_new_name_with_exit_2_and_changes_nothing(self):
        for name in ("my-agent-name", "your-agent-name", "MY-AGENT-NAME", "<your-agent-name>"):
            with self.subTest(name=name):
                rc, out, err = self.run_cli("join", "--dry-run", "--harness", "claude", "--agent", name)
                self.assertEqual(rc, 2, out + err)
                self.assertIn("reserved placeholder name", err)
                self.assertIn("lane-7 or review-bot", err)
                self.assertEqual(err.count("reserved placeholder name"), 1)

    def test_the_printed_example_works_when_copied(self):
        rc, out, err = self.run_cli(*cli.JOIN_EXAMPLE.split()[1:], "--dry-run")
        self.assertNotEqual(rc, 2, out + err)
        self.assertNotIn("reserved", err)

    def test_an_agent_that_already_exists_under_a_now_reserved_name_is_not_locked_out(self):
        from oss import paths
        adir = paths.agent_dir("my-agent-name")
        adir.mkdir(parents=True)
        (adir / "agent.json").write_text(json.dumps({"name": "my-agent-name", "harness": "claude", "scope": "project", "workspace": str(self.root), "session": None,
                                                     }))
        self.assertIsNone(cli.reject_placeholder_name("my-agent-name", joined_ok=True), "run, leave, doctor and capture still accept it")
        with self.assertRaises(SystemExit):
            cli.reject_placeholder_name("my-agent-name")                    # a NEW join under that name is refused
        rc, out, err = self.run_cli("join", "--dry-run", "--harness", "claude", "--agent", "my-agent-name")
        self.assertEqual(rc, 2, "re-joining under the reserved name is still refused")
        self.assertIn("reserved placeholder name", err)


if __name__ == "__main__":
    unittest.main()
