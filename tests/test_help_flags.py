"""GRM-10: every flag has help, the top help says what OSS is, and the harness lists in help match the code (oss/harness/, oss/sync/*_src.py)."""
import argparse, contextlib, io, re, sys, unittest  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from oss import cli, helptext  # noqa: E402
from oss.harness import registry  # noqa: E402


def build_parser():
    """The real parser: cli.main builds it inline, so capture it the moment parse_known_args is first called."""
    got = {}
    orig = argparse.ArgumentParser.parse_known_args

    def spy(self, *a, **k):
        got.setdefault("p", self)
        return orig(self, *a, **k)
    argparse.ArgumentParser.parse_known_args = spy
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["help"])
    finally:
        argparse.ArgumentParser.parse_known_args = orig
    return got["p"]


def walk(parser, path="oss"):
    """Yield (command path, action) for every option and positional, recursing into subcommands."""
    for act in parser._actions:
        if isinstance(act, argparse._SubParsersAction):
            for name, sp in act.choices.items():
                yield from walk(sp, f"{path} {name}")
        elif not isinstance(act, argparse._HelpAction):
            yield path, act


def helptext_of(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), self_exit():
        cli.main(list(argv))
    return " ".join(out.getvalue().split())


@contextlib.contextmanager
def self_exit():
    try:
        yield
    except SystemExit:
        pass


class FlagHelp(unittest.TestCase):
    def test_every_flag_and_argument_has_non_empty_help(self):
        missing = []
        seen = 0
        for path, act in walk(build_parser()):
            if act.help is argparse.SUPPRESS or isinstance(act, argparse._VersionAction):
                continue
            seen += 1
            if not (act.help or "").strip():
                missing.append(f"{path} {'/'.join(act.option_strings) or act.dest}")
        self.assertGreater(seen, 40)
        self.assertEqual(missing, [], "flags without help text")

    def test_the_named_flags_are_described_in_the_real_help_output(self):
        join = helptext_of("join", "--help")
        for want in ("--agent AGENT the name this agent will have", "--scope SCOPE where the harness config is written", "--harness"):
            self.assertIn(want, join)
        self.assertIn("switch back to the previously installed version", helptext_of("update", "--help"))
        leave = helptext_of("leave", "--help")
        self.assertIn("--keep-binding", leave)
        self.assertIn("keep the agent's hub binding and token file", leave)
        self.assertIn("--agent AGENT the agent to remove, as named in `oss join`", leave)

    def test_top_help_says_what_oss_does(self):
        top = helptext_of("--help")
        self.assertIn("OpenSubspace (OSS) lets AI coding agents on your machines send and receive messages", top)
        self.assertLess(top.index("OpenSubspace (OSS) lets"), top.index("positional arguments"))

    def test_harness_ids_are_explained_everywhere_a_harness_is_chosen(self):
        for argv in (("join", "--help"), ("run", "--help")):
            text = helptext_of(*argv)
            for name, what in helptext.HARNESSES.items():
                self.assertIn(f"{name} = {what}", text, argv)
        self.assertIn("agy = Antigravity", helptext_of("join", "--help"))
        self.assertIn("claude = Claude Code", helptext_of("join", "--help"))

    def test_capture_help_names_exactly_the_supported_harnesses(self):
        cap = helptext_of("capture", "--help")
        self.assertIn("capture supports only claude (Claude Code) and codex (OpenAI Codex CLI), not the other harnesses", cap)
        for other in set(helptext.HARNESSES) - set(helptext.CAPTURE):
            self.assertNotIn(f"{other} (", cap)
        self.assertIn("same harnesses as capture", helptext_of("hydrate", "--help"))
        self.assertIn("not the same as `oss join --scope`", cap)


class HelpMatchesCode(unittest.TestCase):
    def test_harness_table_matches_oss_harness(self):
        on_disk = {p.stem for p in (ROOT / "oss" / "harness").glob("*.py") if p.stem not in ("__init__", "etiquette")}
        self.assertEqual(set(helptext.HARNESSES), on_disk, "a harness was added or removed: update helptext.HARNESSES")
        self.assertEqual(set(helptext.HARNESSES), set(registry()))
        for name, mod in registry().items():
            self.assertEqual(mod.NAME, name)

    def test_join_and_run_choices_match_the_harness_table(self):
        parser = build_parser()
        for path, act in walk(parser):
            if path in ("oss join", "oss run") and act.dest == "harness":
                self.assertEqual(set(act.choices), set(helptext.HARNESSES), path)

    def test_capture_list_matches_the_capture_sources(self):
        srcs = {p.stem[:-4] for p in (ROOT / "oss" / "sync").glob("*_src.py") if p.stem != "sources_common"}
        self.assertEqual(set(helptext.CAPTURE), srcs, "capture sources changed: update helptext.CAPTURE")
        from oss.sync import capture
        src = (ROOT / "oss" / "sync" / "capture.py").read_text()
        for name in helptext.CAPTURE:
            self.assertIn(f'harness == "{name}"', src)
        for name in set(helptext.HARNESSES) - set(helptext.CAPTURE):
            with self.assertRaises(ValueError):
                capture.capture(name, "/nonexistent-out")
        for path, act in walk(build_parser()):
            if path in ("oss capture", "oss hydrate") and act.dest == "harness":
                self.assertEqual(set(act.choices), set(helptext.CAPTURE), path)

    def test_scope_help_matches_each_harness(self):
        """The --scope help lists each harness's scopes; if a harness changes its SCOPES the help must change with it."""
        text = helptext_of("join", "--help")
        stated = {"claude": ("project", "local"), "codex": ("user", "project"), "agy": ("user",),
                  "grok": ("project", "user"), "kimi": ("project", "user"), "opencode": ("project", "user")}
        self.assertEqual({n: tuple(m.SCOPES) for n, m in registry().items()}, stated)
        self.assertIn("(claude: project|local; codex: user|project; agy: user; grok, kimi, opencode: project|user)", text)


if __name__ == "__main__":
    unittest.main()
