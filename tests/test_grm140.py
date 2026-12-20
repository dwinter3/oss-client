"""GRM-140 / GRM-36 / GRM-54. hydrate: a wrong --in is an error (exit 2 for a missing dir, as for a missing --workspace; exit 1 for a dir with
no capture data) that names the expected layout, and an input with no usable record warns (exit stays 0); nothing is written. Placeholder agent
names (lowercase too) are refused. `oss self-install --help` points at `oss update --pin`. Fakes only: no Keychain, no `security`, no network, no hub."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh, tree  # noqa: E402


class Hydrate(Fresh):
    def setUp(self):
        super().setUp()
        self.work = self.root / "work"
        (self.work / "w").mkdir(parents=True)
        (self.work / "empty").mkdir()
        (self.work / "nolayout" / "foo").mkdir(parents=True)
        (self.work / "nolayout" / "foo" / "x.txt").write_text("x")
        bad = self.work / "unreadable" / "personal" / "codex" / "memory.fact" / "2025"
        bad.mkdir(parents=True)
        (bad / "a.json.enc").write_text("{}")
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)
        for t in (mock.patch("socket.socket.connect", side_effect=AssertionError("network")), mock.patch("subprocess.run", side_effect=AssertionError("ran a program"))):
            t.start()
            self.addCleanup(t.stop)

    def hyd(self, indir):
        before = tree(self.work)
        rc, out, err = self.run_cli("hydrate", "--harness", "claude", "--in", indir, "--workspace", "w")
        self.assertEqual(tree(self.work), before, "nothing may be written")
        for root in (str(self.root), str(self.home), "/private/var"):
            self.assertNotIn(root, out + err)
        return rc, out, err

    def test_a_missing_in_dir_is_exit_2_naming_the_path_as_typed(self):
        rc, out, err = self.hyd("missing")
        self.assertEqual(rc, 2)
        self.assertIn("--in missing: no such directory", err)

    def test_an_empty_dir_is_exit_1_and_names_the_expected_layout(self):
        for d in ("empty", "nolayout"):
            with self.subTest(d=d):
                rc, out, err = self.hyd(d)
                self.assertEqual(rc, 1)
                self.assertIn(f"no capture data found in {d}", err)
                self.assertIn("<scope>/<harness>/<type>/<yyyy>/<id>.json.enc", err)
                self.assertIn("Nothing was written", err)

    def test_data_with_no_usable_record_warns_with_the_layout_and_keeps_exit_0(self):
        rc, out, err = self.hyd("unreadable")
        self.assertEqual(rc, 0)
        self.assertIn("warning: 0 records were used from unreadable", err)
        self.assertIn("<scope>/<harness>/<type>/<yyyy>/<id>.json.enc", err)
        self.assertIn("--include-own", err)
        self.assertIn("0 record(s) used", out)

    def test_a_missing_workspace_still_exits_2(self):
        rc, out, err = self.run_cli("hydrate", "--harness", "claude", "--in", "empty", "--workspace", "nope")
        self.assertEqual(rc, 2)


class Placeholders(Fresh):
    def test_placeholder_names_are_refused_in_any_case_with_exit_2_and_nothing_written(self):
        before = tree(self.root)
        for name in ("agent_name", "AGENT_NAME", "Agent_Name", "your-agent", "YOUR-AGENT", "NAME", "name", "<agent_name>", "{NAME}", "agent", "Example"):
            with self.subTest(name=name):
                rc, out, err = self.run_cli("join", "--dry-run", "--harness", "claude", "--agent", name)
                self.assertEqual(rc, 2, out + err)
                self.assertIn("reserved placeholder name", err)
        self.assertEqual(tree(self.root), before)

    def test_real_names_that_contain_agent_are_not_refused(self):
        for name in ("agent-7", "my-agent-name-2", "your-agent-names", "agentx", "review-agent", "name-2"):
            with self.subTest(name=name):
                self.assertIsNone(cli.reject_placeholder_name(name))


class PinPointer(Fresh):
    def test_self_install_help_points_at_update_pin(self):
        rc, out, err = self.run_cli("self-install", "--help")
        self.assertEqual(rc, 0)
        self.assertIn("oss update --pin VERSION", " ".join(out.split()))

    def test_the_top_level_help_still_lists_pin(self):
        rc, out, err = self.run_cli("--help")
        self.assertIn("--pin VERSION", out)


if __name__ == "__main__":
    unittest.main()
