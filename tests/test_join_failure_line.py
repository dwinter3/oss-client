"""OC-JOIN-DIE-TWICE-01: a failure inside `oss join`'s rollback block prints its cause ONCE, with one `oss join:` prefix, and the exit code is unchanged.
Before: a CliExit raised by die() inside the block printed its text, and the rollback line printed it again behind "oss: join failed:". Fakes only."""
import sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402
from oss import cli, paths  # noqa: E402


class JoinFailureLine(Env):
    def failing_join(self, name, exc):
        with mock.patch.object(cli.bridged, "bind_agent", side_effect=exc):
            return self.join("claude", name, "--workspace", str(self.root / "ws"))

    def assert_once(self, text, cause, name):
        self.assertEqual(text.count(cause), 1, text)
        self.assertEqual(text.count("oss join:"), 1, text)
        self.assertNotIn("join failed", text)
        self.assertNotIn("oss: oss", text)
        self.assertNotIn("Traceback", text)
        self.assertFalse((paths.agent_dir(name) / "agent.json").exists(), "rolled back")

    def test_a_plain_exception_is_prefixed_once_and_says_rolling_back(self):
        rc, out, err = self.failing_join("t-plain", RuntimeError("bind exploded"))
        self.assertEqual(rc, 1)
        self.assert_once(out + err, "bind exploded", "t-plain")
        self.assertIn("oss join: bind exploded; rolling back", err)

    def test_a_helper_systemexit_with_an_oss_prefix_is_not_prefixed_twice(self):
        rc, out, err = self.failing_join("t-exit", SystemExit("oss: the bind step refused"))
        self.assertEqual(rc, 1)
        self.assert_once(out + err, "the bind step refused", "t-exit")
        self.assertIn("oss join: the bind step refused; rolling back", err)

    def test_a_clioexit_that_already_says_oss_join_is_not_prefixed_twice(self):
        rc, out, err = self.failing_join("t-clix", cli.CliExit(2, "oss join: refused by the helper"))
        self.assertEqual(rc, 1, "the exit code of a rolled-back join is unchanged")
        self.assert_once(out + err, "refused by the helper", "t-clix")

    def test_the_key_error_keeps_its_wording_and_is_printed_once(self):
        # the #124 case through the same line: advice instead of "rolling back"
        from oss import bridged
        with mock.patch.object(cli.bridged, "ensure_inbox_key", side_effect=bridged.InboxKeyError("this filesystem does not support hard links (X)")):
            rc, out, err = self.join("claude", "t-key", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 1)
        self.assert_once(out + err, "does not support hard links", "t-key")
        self.assertIn("oss join: this filesystem does not support hard links (X). Nothing was kept; fix this and run `oss join` again.", err)
        self.assertNotIn("rolling back", err)

    def test_the_line_builder(self):
        self.assertEqual(cli._join_failure_line(RuntimeError("x")), "oss join: x; rolling back")
        self.assertEqual(cli._join_failure_line(cli.CliExit(1, "oss: y")), "oss join: y; rolling back")
        self.assertEqual(cli._join_failure_line(cli.CliExit(1, "z", advice="Fix it.")), "oss join: z. Fix it.")

    def test_die_outside_the_block_is_unchanged_it_prints_once_with_its_own_text(self):
        rc, out, err = self.join("claude", "Bad Name", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 2)
        self.assertEqual((out + err).count("--agent must be"), 1)


if __name__ == "__main__":
    unittest.main()
