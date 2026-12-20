"""TEST-CLI-DOCS-PIN-01: docs/CLI-ERRORS.md is pinned to the CLI. Every `$ oss ...` example on the page is run through the real main() in a temp HOME
(paths normalised to the page's ~/ form) and its exit code and output must equal the page's. Change a message without updating the page and this fails.
Environment probes are fixed (the harness version and daemon probes are patched), so nothing depends on this machine's PATH. Fakes only: no Keychain,
no `security`, no network, no hub, no real harness binary."""
import os, re, shlex, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh  # noqa: E402

PAGE = Path(__file__).resolve().parents[1] / "docs" / "CLI-ERRORS.md"
# The exit code of each example, as the page's prose states it. A new example on the page must be added here on purpose.
EXIT = {
    'oss capture --harness claude --out out --scope persnal': 2,
    'oss agent-add sunny': 2,
    'oss join --harness claude --agent "Bad Name"': 2,
    'oss join --harness claude --agent agent_name': 2,
    'oss join --dry-run --harness claude --agent sunny': 0,
    'oss join --dry-run --harness codex --agent sunny': 2,
    'oss join --harness claude --agent sunny': 1,
    'oss hydrate --harness claude --in missing --workspace proj': 2,
    'oss hydrate --harness claude --in empty --workspace proj': 1,
    'oss join --harness claude --agent sunny --daemon-config nope.json': 1,
    'oss recover-key --agent sunny': 2,
}


_CHOOSE = re.compile(r"\(choose from ([^)]*)\)")
_USAGE = re.compile(r"^usage: .*?(?=^\S+ [a-z-]+: error:|\Z)", re.M | re.S)


def canon(text):
    """Text from argparse itself differs by Python version, so only that part is canonicalised, in the actual output AND the page:
    (1) the `(choose from a, b)` list: newer argparse quotes each choice ('a', 'b'), older ones do not;
    (2) the `usage:` block: its line wrapping is argparse's, so runs of whitespace in it become one space.
    Everything else (our did-you-mean, pointer and example text, every other line) is compared exactly."""
    text = _CHOOSE.sub(lambda m: "(choose from " + m.group(1).replace("'", "") + ")", text)
    return _USAGE.sub(lambda m: " ".join(m.group(0).split()) + "\n", text)


def examples():
    """[(heading, command, expected output)] from every fenced block on the page: a `$ ` line, then its output up to the next `$ ` line or the fence."""
    out, heading, in_block, cur = [], "", False, None
    for line in PAGE.read_text(encoding="utf-8").split("\n"):
        if line.startswith("```"):
            if in_block and cur:
                out.append((heading, cur[0], "\n".join(cur[1]).rstrip("\n")))
            in_block, cur = not in_block, None
            continue
        if not in_block:
            if line.startswith("#"):
                heading = line
            continue
        if line.startswith("$ "):
            if cur:
                out.append((heading, cur[0], "\n".join(cur[1]).rstrip("\n")))
            cur = (line[2:], [])
        elif cur is not None:
            cur[1].append(line)
    return out


class DocsPin(Fresh):
    def setUp(self):
        super().setUp()
        self.work = self.root / "work"
        for d in ("empty", "proj"):
            (self.work / d).mkdir(parents=True)
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)
        for t in (mock.patch("socket.socket.connect", side_effect=AssertionError("network")), mock.patch("subprocess.run", side_effect=AssertionError("ran a program")),
                  mock.patch("subprocess.Popen", side_effect=AssertionError("ran a program")),
                  # the environment probes, fixed: a harness on PATH at a supported version, as on the machine the page was written on
                  mock.patch.object(cli, "version_of", side_effect=lambda exe, *a, **k: ("/fake/" + str(exe), "2.1.300" if "claude" in str(exe) else "0.200.0"))):
            t.start()
            self.addCleanup(t.stop)

    def normalise(self, text):
        for root, label in ((str(self.home / ".oss"), "~/.oss"), (str(self.home), "~"), (str(self.work), "."), (str(self.root), "<tmp>")):
            text = text.replace(root, label)
        return text.rstrip("\n")

    def run_example(self, command):
        argv = shlex.split(command)
        self.assertEqual(argv[0], "oss", command)
        rc, out, err = self.run_cli(*argv[1:])
        return rc, self.normalise(out + err)

    def test_the_page_has_the_examples_this_test_knows_about(self):
        found = [c for _h, c, _o in examples()]
        self.assertEqual(sorted(found), sorted(EXIT), "a page example is missing from EXIT, or EXIT names one the page no longer has")
        self.assertGreaterEqual(len(found), 10)

    def test_every_example_prints_what_the_page_says_with_the_exit_code_the_page_says(self):
        for heading, command, expected in examples():
            with self.subTest(command=command):
                rc, text = self.run_example(command)
                self.assertEqual(rc, EXIT[command], f"exit code of {command!r}")
                m = re.search(r"\(exit (\d)\)", heading)
                if m:
                    self.assertEqual(rc, int(m.group(1)), f"the heading {heading!r} states the exit code")
                self.assertEqual(canon(text), canon(expected), f"output of {command!r} differs from docs/CLI-ERRORS.md")

    def test_both_argparse_spellings_of_the_choices_canonicalise_to_the_same_text(self):
        old = "oss capture: error: argument --scope: invalid choice: 'persnal' (choose from personal, team). Did you mean 'personal'? Run 'oss capture --help'"
        new = old.replace("(choose from personal, team)", "(choose from 'personal', 'team')")
        self.assertNotEqual(old, new)
        self.assertEqual(canon(old), canon(new))
        wrapped = "usage: oss capture [-h]\n                   [--scope {personal,team}]\noss capture: error: x"
        flat = "usage: oss capture [-h] [--scope {personal,team}]\noss capture: error: x"
        self.assertEqual(canon(wrapped), canon(flat))

    def test_a_real_wording_change_still_fails_after_canonicalising(self):
        base = "oss capture: error: argument --scope: invalid choice: 'persnal' (choose from 'personal', 'team'). Did you mean 'personal'? Run 'oss capture --help' for all options."
        for changed in (base.replace("Did you mean", "Maybe"), base.replace("for all options", "for every option"), base.replace("'persnal'", "'persnl'"),
                        base.replace("'personal', 'team'", "'personal', 'group'"), base.replace(" Run 'oss capture --help'", "")):
            self.assertNotEqual(canon(base), canon(changed), changed)

    def test_the_parser_extracts_blocks_with_several_examples(self):
        cmds = [c for _h, c, _o in examples()]
        self.assertIn('oss join --harness claude --agent "Bad Name"', cmds)
        self.assertIn("oss join --harness claude --agent agent_name", cmds)
        bad = next(o for _h, c, o in examples() if c.endswith('"Bad Name"'))
        self.assertTrue(bad.startswith("oss: --agent must be 2-48"), bad)
        self.assertNotIn("$ ", bad)


if __name__ == "__main__":
    unittest.main()
