"""GRM-08: reject conflicting duplicate --harness flags on join, capture, and hydrate."""
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402


class DuplicateHarnessTests(unittest.TestCase):
    def invoke(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as exc:
                rc = exc.code if isinstance(exc.code, int) else 1
                if not isinstance(exc.code, int):
                    err.write(str(exc.code) + "\n")
        return rc, out.getvalue(), err.getvalue()

    def test_join_conflicting_harness_exits_2(self):
        with mock.patch.object(cli, "cmd_join", side_effect=AssertionError("cmd_join must not run")):
            rc, _out, err = self.invoke("join", "--harness", "claude", "--harness", "codex", "--agent", "a")
            self.assertEqual(rc, 2)
            self.assertIn("--harness given twice (claude, codex); pass it once", err)

            # Normalization applies before conflict comparison
            rc2, _out2, err2 = self.invoke("join", "--harness", "Claude Code", "--harness", "Codex CLI", "--agent", "a")
            self.assertEqual(rc2, 2)
            self.assertIn("--harness given twice (claude, codex); pass it once", err2)

    def test_join_same_harness_repeated_and_single_work(self):
        seen = []
        with mock.patch.object(cli, "cmd_join", side_effect=lambda a: seen.append(a.harness) or 0):
            for argv in (
                ("join", "--harness", "claude", "--agent", "a"),
                ("join", "--harness", "claude", "--harness", "claude", "--agent", "a"),
                ("join", "--harness", "Claude", "--harness", "claude", "--agent", "a"),
                ("join", "--harness", "Claude Code", "--harness", "CLAUDE", "--agent", "a"),
            ):
                with self.subTest(argv=argv):
                    rc, _out, err = self.invoke(*argv)
                    self.assertEqual(rc, 0, err)
        self.assertEqual(seen, ["claude", "claude", "claude", "claude"])

    def test_capture_conflicting_and_same_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cli, "cmd_capture", side_effect=AssertionError("cmd_capture must not run")):
                rc, _out, err = self.invoke("capture", "--harness", "claude", "--harness", "codex", "--out", tmp)
                self.assertEqual(rc, 2)
                self.assertIn("--harness given twice (claude, codex); pass it once", err)

            seen = []
            with mock.patch.object(cli, "cmd_capture", side_effect=lambda a: seen.append(a.harness) or 0):
                for argv in (
                    ("capture", "--harness", "codex", "--out", tmp),
                    ("capture", "--harness", "Codex CLI", "--harness", "codex", "--out", tmp),
                ):
                    with self.subTest(argv=argv):
                        rc, _out, err = self.invoke(*argv)
                        self.assertEqual(rc, 0, err)
            self.assertEqual(seen, ["codex", "codex"])

    def test_hydrate_conflicting_and_same_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cli, "cmd_hydrate", side_effect=AssertionError("cmd_hydrate must not run")):
                rc, _out, err = self.invoke("hydrate", "--harness", "codex", "--harness", "claude", "--workspace", tmp)
                self.assertEqual(rc, 2)
                self.assertIn("--harness given twice (codex, claude); pass it once", err)

            seen = []
            with mock.patch.object(cli, "cmd_hydrate", side_effect=lambda a: seen.append(a.harness) or 0):
                for argv in (
                    ("hydrate", "--harness", "claude", "--workspace", tmp),
                    ("hydrate", "--harness", "Claude", "--harness", "claude", "--workspace", tmp),
                ):
                    with self.subTest(argv=argv):
                        rc, _out, err = self.invoke(*argv)
                        self.assertEqual(rc, 0, err)
            self.assertEqual(seen, ["claude", "claude"])


if __name__ == "__main__":
    unittest.main()
