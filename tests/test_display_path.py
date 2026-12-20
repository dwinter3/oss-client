"""REF-CLI-PRETTY-01: paths.display_path is the one place a path is turned into the form a user sees. Fakes only: temp dirs, no network, no keychain."""
import os, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli, paths  # noqa: E402


class DisplayPath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.real = Path(os.path.realpath(self.tmp.name))
        self.home = self.real / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "OSS_HOME": str(self.home / ".oss")})
        env.start()
        self.addCleanup(env.stop)

    def test_typed_wins_over_the_path(self):
        self.assertEqual(paths.display_path("/abs/resolved/x.json", typed="rel/x.json"), "rel/x.json")
        self.assertEqual(paths.display_path("/abs/resolved/x.json", typed=str(self.home / "x.json")), "~/x.json")   # typed absolute under home is still shortened

    def test_under_home_shows_tilde_and_under_oss_home_shows_dot_oss(self):
        self.assertEqual(paths.display_path(self.home / "a" / "b"), "~/a/b")
        self.assertEqual(paths.display_path(self.home), "~")
        self.assertEqual(paths.display_path(self.home / ".oss" / "agents" / "x"), "~/.oss/agents/x")

    def test_a_custom_oss_home_is_named_oss_home(self):
        with mock.patch.dict(os.environ, {"OSS_HOME": str(self.real / "elsewhere")}):
            self.assertEqual(paths.display_path(self.real / "elsewhere" / "bin"), "$OSS_HOME/bin")

    def test_outside_home_is_returned_as_is_and_a_sibling_prefix_is_not_a_match(self):
        self.assertEqual(paths.display_path("/opt/tools/claude"), "/opt/tools/claude")
        self.assertEqual(paths.display_path(str(self.home) + "-other/x"), str(self.home) + "-other/x")

    def test_a_symlinked_home_and_its_realpath_both_shorten(self):
        link = self.real / "link"
        link.symlink_to(self.home)
        with mock.patch.dict(os.environ, {"HOME": str(link), "OSS_HOME": str(link / ".oss")}):
            self.assertEqual(paths.display_path(link / "p"), "~/p")
            self.assertEqual(paths.display_path(self.home / "p"), "~/p")      # the realpath spelling (macOS /private/var)

    def test_the_harness_home_is_an_extra_base(self):
        other = self.real / "userhome"
        self.assertEqual(paths.display_path(other / "x", user_home=str(other)), "~/x")
        self.assertEqual(paths.display_path(other / "x"), str(other / "x"))

    def test_home_unset_does_not_raise_and_leaves_other_paths_alone(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HOME", None)
            with mock.patch("pathlib.Path.home", side_effect=RuntimeError("no home")), mock.patch("os.path.expanduser", side_effect=lambda p: p):
                self.assertEqual(paths.display_path("/opt/x"), "/opt/x")
                self.assertEqual(paths.display_path("rel/x"), "rel/x")

    def test_it_never_touches_the_disk(self):
        self.assertEqual(paths.display_path(self.home / "does" / "not" / "exist"), "~/does/not/exist")

    def test_the_daemon_config_error_comes_from_paths_with_the_same_text(self):
        for typed, want in (("nope/x.json", "oss: daemon config nope/x.json not found"), (str(self.home / "c" / "b.json"), "oss: daemon config ~/c/b.json not found")):
            with self.assertRaises(SystemExit) as cm:
                paths.daemon_config_path(typed)
            self.assertEqual(str(cm.exception), want)

    def test_pretty_and_redact_home_are_thin_over_the_helper(self):
        self.assertEqual(cli._pretty(self.home / "q"), paths.display_path(self.home / "q"))
        self.assertIn("~/.oss", cli._redact_home(str(self.home / ".oss" / "x")))
        self.assertNotIn(str(self.home), cli._redact_home(f"in {self.home}/z and /opt/y"))


if __name__ == "__main__":
    unittest.main()
