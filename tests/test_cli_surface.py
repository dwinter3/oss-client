"""TEST-HELP-01: pin the oss CLI help surface.

On a fresh HOME and OSS_HOME, with sockets blocked, this runs `oss`, `oss --help`,
`oss help`, `oss help <topic>` for every topic in helptext.TOPICS, `oss <cmd> --help`
for every subcommand the parser knows, and `oss <cmd> --json` for each of those
commands. The subcommand list comes from the parser, not a written inventory, so a
new command with no help text does not pass.

Help stdout and stderr are compared to tests/golden/cli after paths are normalised.
COLUMNS is 80 so wrapping does not follow the terminal. Exact bytes are compared
only on the Python minor recorded in tests/golden/cli/VERSION (argparse usage
differs on other minors). Rewrite both with:

    OSS_REGEN_GOLDEN=1 sh tools/test.sh -p test_cli_surface.py

Exit codes, command lists, `--json` and the path scan run on every Python.
`wake` and `identity` stay guessed-command aliases (`oss help wake`, `oss help identity`)
and are hidden with argparse.SUPPRESS, so a new subcommand with no help text does not pass.
`oss run --json` is rejected. Doctor text and JSON say `<source checkout>` instead of an
absolute path outside HOME and OSS_HOME.
"""
import argparse, contextlib, gc, io, json, os, re, sys, tempfile, unittest, warnings  # noqa: E401
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from oss import cli, helptext  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "golden" / "cli"
REGEN = os.environ.get("OSS_REGEN_GOLDEN") == "1"
# Guessed-command aliases. Visible commands are every other subcommand; each of those has help text.
HIDDEN_ALIASES = frozenset({"wake", "identity"})
JSON_COMMANDS = frozenset({"doctor", "status", "whoami"})
JSON_ONLY = "--json is supported only by doctor, status and whoami"
# Fresh home, nothing joined: doctor warns (exit 1); status and whoami exit 0.
JSON_EXIT = {"doctor": 1, "status": 0, "whoami": 0}
TOKEN_RE = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[abprs]-[A-Za-z0-9\-]{10,}"
    r"|\bsk-[A-Za-z0-9]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|(?<![A-Za-z0-9_\-])(?=[A-Za-z0-9_\-]*[A-Za-z])(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{43,}(?![A-Za-z0-9_\-])"
)


def build_parser():
    """The real parser: cli.main builds it inline, so capture it on the first parse."""
    got = {}
    orig = argparse.ArgumentParser.parse_known_args

    def spy(self, *a, **k):
        got.setdefault("p", self)
        return orig(self, *a, **k)

    argparse.ArgumentParser.parse_known_args = spy
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.main(["help"])
            except SystemExit:
                pass
    finally:
        argparse.ArgumentParser.parse_known_args = orig
    return got["p"]


def subparsers_of(parser):
    return next(act for act in parser._actions if isinstance(act, argparse._SubParsersAction))


def names_in_bare(err):
    """Command names printed by a bare `oss` (the `commands:` block on stderr)."""
    chunk = err.split("commands:\n", 1)[1].split("\n\n", 1)[0]
    return [ln[2:].split()[0] for ln in chunk.splitlines() if ln.startswith("  ") and ln[2:].split()]


def names_in_top(out):
    """Command names in the positional COMMAND section of `oss --help`, not the epilog.

    Python 3.11 and 3.12 put a long name such as self-install on its own line when the
    help column is narrow. Later minors put the name and the help text on one line.
    """
    chunk = out.split("positional arguments:\n", 1)[1]
    for sep in ("\noptions:\n", "\noptional arguments:\n"):
        if sep in chunk:
            chunk = chunk.split(sep, 1)[0]
            break
    names = []
    for ln in chunk.splitlines():
        m = re.match(r"    (\S+)(?:\s{2,}\S.*)?\s*$", ln)
        if m:
            names.append(m.group(1))
    return names


def _this_minor():
    return f"{sys.version_info.major}.{sys.version_info.minor}"


class CliSurface(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.oss_home = self.home / ".oss"
        self.home.mkdir()
        self.oss_home.mkdir()
        keys = ("HOME", "OSS_HOME", "OSS_DAEMON_CONFIG", "COLUMNS")
        old = {k: os.environ.get(k) for k in keys}
        os.environ["HOME"] = str(self.home)
        os.environ["OSS_HOME"] = str(self.oss_home)
        os.environ["COLUMNS"] = "80"
        os.environ.pop("OSS_DAEMON_CONFIG", None)

        def restore():
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        self.addCleanup(restore)
        self.net = {"n": 0}

        def offline(*_a, **_k):
            self.net["n"] += 1
            raise OSError("offline")

        for target in ("socket.socket.connect", "socket.create_connection", "urllib.request.urlopen"):
            patcher = mock.patch(target, offline)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.parser = build_parser()
        self.sub = subparsers_of(self.parser)
        self.commands = sorted(self.sub.choices)

    def invoke(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            gc.collect()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = cli.main(list(argv))
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
            gc.collect()
        return rc, out.getvalue(), err.getvalue()

    def normalise(self, text):
        for src, dst in ((str(self.oss_home), "$OSS_HOME"), (str(self.home), "~")):
            text = text.replace(src, dst)
        return text

    def help_cases(self):
        cases = [("bare", []), ("top-help", ["--help"]), ("help", ["help"])]
        for topic in sorted(helptext.TOPICS):
            cases.append((f"help-{topic}", ["help", topic]))
        for name in self.commands:
            cases.append((f"cmd-{name}", [name, "--help"]))
        return cases

    def assert_clean(self, blob, label, *, allow_checkout=False):
        self.assertNotIn(str(self.home), blob, label)
        self.assertNotIn(str(self.oss_home), blob, label)
        self.assertIsNone(TOKEN_RE.search(blob), label)
        scrubbed = blob.replace(str(ROOT), "") if allow_checkout else blob
        self.assertNotIn("/Users/", scrubbed, label)
        self.assertNotIn("/home/", scrubbed, label)
        if not allow_checkout:
            self.assertNotIn(str(ROOT), blob, label)

    def test_readme_documents_the_regen_switch(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("OSS_REGEN_GOLDEN=1 sh tools/test.sh -p test_cli_surface.py", readme)

    def test_help_exit_codes_and_paths(self):
        """Exit codes and the path scan, on every Python. COLUMNS=80 pins wrapping."""
        self.assertEqual(os.environ.get("COLUMNS"), "80")
        for slug, argv in self.help_cases():
            with self.subTest(slug=slug):
                rc, out, err = self.invoke(argv)
                want = 2 if argv == [] else 0
                self.assertEqual(rc, want, slug)
                self.assert_clean(out + err, slug)
        self.assertEqual(self.invoke(["help"])[1:], self.invoke(["--help"])[1:])
        self.assertEqual(self.net["n"], 0)

    def test_help_outputs_match_goldens(self):
        here = _this_minor()
        version_path = GOLDEN / "VERSION"
        if REGEN:
            GOLDEN.mkdir(parents=True, exist_ok=True)
            version_path.write_text(here + "\n", encoding="utf-8")
        recorded = version_path.read_text(encoding="utf-8").strip()
        if here != recorded:
            self.skipTest(f"help goldens were recorded on Python {recorded}; this interpreter is {here}")
        expected = {"VERSION"}
        for slug, argv in self.help_cases():
            with self.subTest(slug=slug):
                _rc, out, err = self.invoke(argv)
                out, err = self.normalise(out), self.normalise(err)
                expected.add(f"{slug}.stdout")
                expected.add(f"{slug}.stderr")
                out_p, err_p = GOLDEN / f"{slug}.stdout", GOLDEN / f"{slug}.stderr"
                if REGEN:
                    out_p.write_text(out, encoding="utf-8")
                    err_p.write_text(err, encoding="utf-8")
                self.assertEqual(out_p.read_text(encoding="utf-8"), out, slug)
                self.assertEqual(err_p.read_text(encoding="utf-8"), err, slug)
        on_disk = {p.name for p in GOLDEN.glob("*") if p.is_file()} if GOLDEN.is_dir() else set()
        if REGEN:
            for name in on_disk - expected:
                (GOLDEN / name).unlink()
            on_disk = {p.name for p in GOLDEN.glob("*") if p.is_file()}
        self.assertEqual(on_disk, expected)

    def test_every_subcommand_is_listed(self):
        bare = set(names_in_bare(self.invoke([])[2]))
        top = set(names_in_top(self.invoke(["--help"])[1]))
        self.assertTrue(bare, "bare oss printed no command list")
        self.assertTrue(top, "oss --help printed no command list")
        actions = {ch.dest: ch.help for ch in self.sub._choices_actions}
        visible, hidden, no_help = set(), set(), []
        for name in self.commands:
            help_text = actions.get(name)
            # SUPPRESS aliases are removed from the choice rows (argparse would print the sentinel).
            if help_text == argparse.SUPPRESS or (name in HIDDEN_ALIASES and name not in actions):
                hidden.add(name)
            elif name not in actions or not help_text:
                no_help.append(name)
            else:
                visible.add(name)
        self.assertEqual(no_help, [], "a subcommand has no help text")
        self.assertEqual(hidden, HIDDEN_ALIASES)
        self.assertEqual(visible, bare)
        self.assertEqual(visible, top)
        self.assertTrue(hidden.isdisjoint(bare))
        self.assertTrue(hidden.isdisjoint(top))

    def test_json_is_listed_only_for_doctor_status_and_whoami(self):
        found = set()
        for name in self.commands:
            opts = {opt for act in self.sub.choices[name]._actions for opt in act.option_strings}
            text = self.invoke([name, "--help"])[1]
            if "--json" in opts:
                found.add(name)
                self.assertIn("--json", text, name)
            else:
                self.assertNotIn("--json", text, name)
        self.assertEqual(found, JSON_COMMANDS)
        lines = [ln.strip() for ln in self.invoke(["--help"])[1].splitlines() if "--json" in ln]
        self.assertTrue(lines)
        for ln in lines:
            self.assertTrue(any(n in ln for n in JSON_COMMANDS), ln)

    def test_json_exit_codes(self):
        for name in self.commands:
            with self.subTest(cmd=name):
                rc, out, err = self.invoke([name, "--json"])
                self.assertEqual(self.net["n"], 0, name)
                if name in JSON_COMMANDS:
                    self.assertEqual(rc, JSON_EXIT[name], name)
                    self.assertEqual(err, "")
                    json.loads(out)
                else:
                    self.assertEqual(rc, 2, name)
                    self.assertEqual(out, "")
                    self.assertIn(JSON_ONLY if name == "run" else "--json", err, name)

    def test_run_json_names_the_flag(self):
        rc, out, err = self.invoke(["run", "--json"])
        self.assertEqual((rc, out), (2, ""))
        self.assertIn(JSON_ONLY, err)

    def test_doctor_json_hides_the_checkout_path(self):
        rc, out, err = self.invoke(["doctor", "--json"])
        self.assertEqual((rc, err), (1, ""))
        json.loads(out)
        self.assert_clean(out, "doctor --json")
        self.assertIn("<source checkout>", out)
        rc_t, out_t, err_t = self.invoke(["doctor"])
        self.assertEqual(err_t, "")
        self.assertEqual(rc_t, 1)
        self.assert_clean(out_t, "doctor")
        self.assertIn("<source checkout>", out_t)

    def test_stale_v014_reports_already_match_main(self):
        """GRM-92, GRM-95, GRM-97 and GRM-98 were filed against installed v0.1.4.
        Current main already behaves this way, so the cases are pinned here."""
        rc, out, err = self.invoke([])
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("no command given", err)
        self.assertIn("commands:", err)
        self.assertNotIn("arguments are required", err)
        for name in ("whoami", "who"):
            self.assertIn(name, err)

        rc, out, err = self.invoke(["help", "wake"])
        self.assertEqual((rc, err), (0, ""))
        self.assertNotIn("invalid choice", out)
        self.assertIn("Daemon: yes", out)

        rc, out, err = self.invoke(["doctor", "mybot"])
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("`oss doctor --agent mybot`", err)

        for name in ("whoami", "who"):
            self.assertIn(name, self.commands)
            rc, out, err = self.invoke([name])
            self.assertNotIn("invalid choice", out + err, name)
            self.assertNotIn("unknown command", out + err, name)

    def test_other_output_hides_home_and_tokens(self):
        invocations = [(slug, argv) for slug, argv in self.help_cases()]
        invocations += [(f"{name} --json", [name, "--json"]) for name in self.commands if name != "doctor"]
        for label, argv in invocations:
            with self.subTest(label=label):
                _rc, out, err = self.invoke(argv)
                self.assert_clean(out + err, label)


if __name__ == "__main__":
    unittest.main()
