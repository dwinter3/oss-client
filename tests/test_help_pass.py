"""GRM-33 (with GRM-43/45/49/55): leave, update and top-level help say exactly what happens; `oss handoff` suggests capture and push;
every argparse argument in cli.py carries a help= (source check, so a future flag cannot ship undocumented)."""
import ast, contextlib, io, re, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli, helptext  # noqa: E402
from test_help_flags import build_parser, walk  # noqa: E402


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, " ".join(out.getvalue().split()), " ".join(err.getvalue().split())


class LeaveHelp(unittest.TestCase):
    def test_leave_says_what_is_removed_and_that_the_client_stays(self):
        rc, out, _ = run("leave", "--help")
        self.assertEqual(rc, 0)
        for want in ("harness config edits join made are reverted", "daemon drop-in is removed", "hub binding is revoked",
                     "~/.oss/agents/NAME is deleted", "oss marketplace is also removed from Claude Code",
                     "The oss client itself stays installed", "daemon is not stopped or restarted"):
            self.assertIn(want, out)

    def test_leave_flags_are_described(self):
        _, out, _ = run("leave", "--help")
        self.assertIn("--agent AGENT the agent to remove, as named in `oss join` (`oss status` lists", out)
        self.assertIn("--keep-binding keep the agent's hub binding and token file, so a later `oss join` of the same name reuses them", out)
        self.assertIn("the harness config edits and the daemon drop-in are still undone", out)
        self.assertIn("agent.json) is removed", out)

    def test_the_leave_claims_match_the_code(self):
        src = (ROOT / "oss" / "cli.py").read_text()
        body = src[src.index("def _teardown"):src.index("# --------------------------------------------------------------------------- doctor")]
        for needle in ("drop_dropin", "unbind(name)", "shutil.rmtree(adir", '"marketplace", "remove", "oss"', "written.json", "agent.json"):
            self.assertIn(needle, body)
        self.assertNotRegex(body, r"installer|self_install|uninstall|pip |rmtree\(paths\.home\(\)\)")   # leave never removes the client
        self.assertIn("keep_binding", body)

    def test_top_level_list_has_the_leave_summary(self):
        _, out, _ = run("--help")
        self.assertIn("leave stop using OSS for one agent", out)


class UpdateHelp(unittest.TestCase):
    def test_update_summary_mentions_rollback_at_the_top_level(self):
        _, out, _ = run("--help")
        self.assertIn("--rollback returns to the previous version", out)
        self.assertIn("update [--from WHEEL] [--tag TAG] [--rollback] [--pin VERSION | --unpin]", out)

    def test_rollback_pin_and_unpin_are_described(self):
        _, out, _ = run("update", "--help")
        self.assertIn("--rollback switch back to the previously installed version", out)
        self.assertIn("nothing is downloaded", out)
        self.assertIn("--pin VERSION record VERSION as pinned", out)
        self.assertIn("does nothing (unless --from or --tag is given) until --unpin; it does not install VERSION", out)
        self.assertIn("--unpin remove the pin set by --pin, so `oss update` installs new releases again", out)

    def test_from_and_tag_describe_their_sources_and_pin_override(self):
        rc, out, _ = run("update", "--help")
        self.assertEqual(rc, 0)
        self.assertIn("--from SOURCE install this local oss_client wheel instead of downloading a release; overrides an update pin", out)
        self.assertIn("--tag TAG download and install this release tag from --repo instead of the latest release; overrides an update pin", out)

    def test_the_pin_claims_match_the_installer(self):
        src = (ROOT / "oss" / "installer.py").read_text()
        self.assertIn("if pin and not a.source and not a.tag:", src)       # the no-op the help describes
        self.assertIn('(home / "pin").write_text(a.pin', src)               # pin records, never installs
        self.assertIn('(home / "pin").unlink(missing_ok=True)', src)


class SelfInstallHelp(unittest.TestCase):
    def test_description_covers_purpose_managed_venv_shims_and_when_to_use(self):
        rc, out, _ = run("self-install", "--help")
        self.assertEqual(rc, 0)
        for want in ("Install a downloaded oss_client wheel into a versioned, uv-managed virtual environment under OSS_HOME",
                     "flip the stable oss and oss-shim symlinks to it",
                     "Use this for the first install from a downloaded wheel",
                     "use `oss update` for later upgrades"):
            self.assertIn(want, out)

    def test_wheel_describes_the_required_existing_file_and_name(self):
        rc, out, _ = run("self-install", "--help")
        self.assertEqual(rc, 0)
        self.assertIn("--wheel WHEEL path to an existing downloaded file named", out)
        self.assertIn("oss_client-<version>-<python>-<abi>-<platform>.whl", out)

    def test_common_options_include_the_user_facing_install_command(self):
        rc, out, _ = run("--help")
        self.assertEqual(rc, 0)
        self.assertIn("self-install --wheel WHEEL", out)


class TopLevelOptions(unittest.TestCase):
    def test_common_options_name_only_real_flags_of_real_commands(self):
        parser = build_parser()
        flags = {}
        for path, act in walk(parser):
            flags.setdefault(path.split()[-1], set()).update(act.option_strings)
        for line in helptext.COMMON_OPTIONS.splitlines()[1:]:
            cmd, rest = line.split(None, 1)
            self.assertIn(cmd, flags, line)
            for flag in re.findall(r"--[a-z-]+", rest):
                self.assertIn(flag, flags[cmd], f"`oss {cmd}` has no {flag}")

    def test_top_level_help_lists_the_options_block(self):
        _, out, _ = run("--help")
        self.assertIn("Common options (run `oss <command> --help` for all of them):", out)


class JoinScope(unittest.TestCase):
    def test_join_scope_names_the_places_inline_not_see_each_harness(self):
        _, out, _ = run("join", "--help")
        self.assertNotIn("see each harness", out)
        self.assertIn("claude: project|local; codex: user|project; agy: user; grok, kimi, opencode: project|user", out)
        self.assertIn("project (this workspace only)", out)


class HandoffHint(unittest.TestCase):
    def test_handoff_suggests_capture_and_push_and_runs_nothing(self):
        with mock.patch.object(cli, "cmd_capture", side_effect=AssertionError("must not run")), \
                mock.patch.object(cli, "cmd_push", side_effect=AssertionError("must not run"), create=True):
            rc, out, err = run("handoff")
        self.assertEqual(rc, 2)
        self.assertIn("unknown command 'handoff'. Did you mean 'capture'?", err)
        self.assertIn("`oss capture` reads a harness's history into files, and `oss push` then uploads them to your scope", err)
        self.assertEqual(out, "")

    def test_handoff_is_case_insensitive_and_other_suggestions_are_unchanged(self):
        self.assertIn("Did you mean 'capture'?", run("HANDOFF")[2])
        rc, _, err = run("diagnose")
        self.assertIn("Did you mean 'doctor'?", err)
        self.assertNotIn("Note:", err)
        rc, _, err = run("zzzzzz")
        self.assertNotIn("Did you mean", err)

    def test_the_suggestion_map_points_at_real_commands(self):
        parser = build_parser()
        names = set(next(a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict) and "join" in a.choices).choices)
        for word, target in cli._CMD_ALIASES.items():
            self.assertIn(target, names, word)
        for word in cli._CMD_HINTS:
            self.assertIn(word, cli._CMD_ALIASES)
        self.assertIn("push", names)


class EveryArgumentHasHelp(unittest.TestCase):
    def test_source_check_every_add_argument_has_a_non_empty_help(self):
        tree = ast.parse((ROOT / "oss" / "cli.py").read_text())
        missing, seen = [], 0
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "add_argument":
                seen += 1
                kw = {k.arg: k.value for k in n.keywords}
                if kw.get("action") is not None and getattr(kw["action"], "value", None) == "version":
                    continue
                h = kw.get("help")
                if h is None or (isinstance(h, ast.Constant) and not str(h.value).strip()):
                    missing.append(f"line {n.lineno}: {ast.unparse(n)[:70]}")
        self.assertGreater(seen, 40)
        self.assertEqual(missing, [], "argparse arguments without help=")

    def test_every_subcommand_has_a_help_line_in_the_top_level_list(self):
        _, out, _ = run("--help")
        for cmd in ("join", "leave", "doctor", "status", "run", "capture", "hydrate", "push", "pull", "update", "self-install"):
            self.assertRegex(out, rf"\b{cmd}\s+\S")

    def test_the_source_check_would_catch_a_missing_help(self):
        tree = ast.parse('p.add_argument("--x")\np.add_argument("--y", help="")\np.add_argument("--z", help="ok")')
        bad = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
               and ({k.arg: k.value for k in n.keywords}.get("help") is None or not str(getattr({k.arg: k.value for k in n.keywords}["help"], "value", "x")).strip())]
        self.assertEqual(len(bad), 2)


if __name__ == "__main__":
    unittest.main()
