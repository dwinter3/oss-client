"""GRM-74b: a source checkout is not a doctor warning; a managed install missing its venv or PATH still is."""
import json, os, shutil, sys, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import diag, paths  # noqa: E402
from test_cli import Env  # noqa: E402


class SourceCheckout(Env):
    def join_agent(self):
        self.assertEqual(self.join("opencode", "t-s", "--share-logs", "no", "--session", "s", "--workspace", str(self.root / "w"))[0], 0)

    def strip_install(self):
        """No managed venv, no oss on PATH: what a developer's machine looks like."""
        shutil.rmtree(self.ossh / "versions")
        (self.ossh / "state.json").unlink()
        (self.ossh / "bin" / "oss").unlink()
        os.environ["PATH"] = str(self.bin) + os.pathsep + "/usr/bin" + os.pathsep + "/bin"

    def doctor(self):
        rc, out, _ = self.run_cli("doctor", "--json")
        return rc, json.loads(out)

    def test_source_checkout_with_a_healthy_agent_exits_0_with_ok_notes(self):
        self.join_agent()
        self.strip_install()
        with mock.patch.object(diag, "source_checkout", return_value=Path("/work/oss-client/oss")):
            rc, d = self.doctor()
        by = {c["name"]: c for c in d["checks"] if "agent" not in c}
        for n in ("managed venv", "PATH"):
            self.assertEqual(by[n]["status"], "ok", by[n])
            self.assertIn("source checkout at <source checkout>", by[n]["detail"])
            self.assertNotIn("/work/oss-client", by[n]["detail"])
        self.assertEqual((rc, d["ok"]), (0, True), [c for c in d["checks"] if c["status"] != "ok"])

    def test_managed_install_missing_venv_and_path_still_warns_and_exits_1(self):
        self.join_agent()
        self.strip_install()
        with mock.patch.object(diag, "source_checkout", return_value=None):
            rc, d = self.doctor()
        by = {c["name"]: c for c in d["checks"] if "agent" not in c}
        self.assertEqual((by["managed venv"]["status"], by["PATH"]["status"]), ("warn", "warn"))
        self.assertEqual((rc, d["ok"]), (1, False))

    def test_no_agents_still_exits_1_even_from_a_checkout(self):
        self.strip_install()
        with mock.patch.object(diag, "source_checkout", return_value=Path("/work/oss-client/oss")):
            rc, d = self.doctor()
        self.assertEqual(rc, 1)
        self.assertEqual(next(c for c in d["checks"] if c["name"] == "joined agents")["status"], "warn")
        self.assertEqual(next(c for c in d["checks"] if c["name"] == "managed venv")["status"], "ok")

    def test_json_names_are_the_same_in_both_modes(self):
        self.join_agent()
        self.strip_install()
        names = []
        for src in (Path("/x/oss"), None):
            with mock.patch.object(diag, "source_checkout", return_value=src):
                names.append([c["name"] for c in self.doctor()[1]["checks"]])
        self.assertEqual(names[0], names[1])

    def test_a_present_managed_venv_is_reported_as_such_even_in_a_checkout(self):
        self.join_agent()
        with mock.patch.object(diag, "source_checkout", return_value=Path("/x/oss")):
            _, d = self.doctor()
        venv = next(c for c in d["checks"] if c["name"] == "managed venv")
        self.assertNotIn("source checkout", venv["detail"])


class Detect(unittest.TestCase):
    def test_this_repo_checkout_is_detected_and_managed_trees_are_not(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            with mock.patch.dict(os.environ, {"OSS_HOME": t, "HOME": t}):
                got = diag.source_checkout()
        repo = Path(diag.__file__).resolve().parent
        self.assertTrue(got == repo or got is None)        # None only if the suite itself runs from an installed copy
        if (repo.parent / ".git").exists():
            self.assertEqual(got, repo)
        with tempfile.TemporaryDirectory() as t:
            t = os.path.realpath(t)
            pkg = Path(t) / "versions" / "1" / "venv" / "lib" / "site-packages" / "oss"
            pkg.mkdir(parents=True)
            (Path(t) / ".git").mkdir()                      # even inside a git tree, a managed location is not a checkout
            with mock.patch.dict(os.environ, {"OSS_HOME": t, "HOME": t}), mock.patch.object(diag, "__file__", str(pkg / "diag.py")):
                self.assertIsNone(diag.source_checkout())

    def test_a_git_repo_higher_up_such_as_dotfiles_in_home_does_not_make_an_install_a_checkout(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            t = os.path.realpath(t)
            (Path(t) / ".git").mkdir()                      # ~ is a dotfiles repo
            pkg = Path(t) / ".local" / "lib" / "python3.13" / "site-packages" / "oss"
            pkg.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"OSS_HOME": str(Path(t) / ".oss"), "HOME": t}), \
                    mock.patch.object(diag, "__file__", str(pkg / "diag.py")):
                self.assertIsNone(diag.source_checkout())


if __name__ == "__main__":
    unittest.main()
