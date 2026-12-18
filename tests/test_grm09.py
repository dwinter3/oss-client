"""GRM-09: `oss capture` rejects future --since (exit 2) and warns + exits 1 on 0-record captures."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402


class CaptureEmptyAndFutureSinceTests(unittest.TestCase):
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

    def _seed_claude_history(self, home: Path, ts: str = "2026-01-15T10:00:00Z"):
        proj = home / ".claude" / "projects" / "-tmp-demo"
        proj.mkdir(parents=True, exist_ok=True)
        row = {
            "type": "user",
            "timestamp": ts,
            "sessionId": "ses-demo",
            "message": {"role": "user", "content": "check deployment status"},
        }
        (proj / "ses-demo.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    def test_future_since_exits_2_without_writing_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, out_dir = root / "home", root / "out"
            self._seed_claude_history(home)

            rc, out, err = self.invoke(
                "capture", "--plaintext", "--harness", "claude", "--out", str(out_dir),
                "--user-home", str(home), "--since", "2099-01-01",
            )
            self.assertEqual(rc, 2)
            self.assertEqual(out, "")
            self.assertIn("--since 2099-01-01 is in the future", err)
            self.assertFalse((out_dir / "summary.json").exists())

    def test_empty_history_exits_1_with_redacted_warning_and_no_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, out_dir = root / "home", root / "out"
            home.mkdir()

            for harness in ("claude", "codex"):
                with self.subTest(harness=harness):
                    target = out_dir / harness
                    rc, out, err = self.invoke(
                        "capture", "--plaintext", "--harness", harness, "--out", str(target),
                        "--user-home", str(home),
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(out, "")
                    self.assertIn(f"no {harness} history found under ~/.{harness}", err)
                    self.assertNotIn(str(home), err)
                    self.assertFalse((target / "summary.json").exists())

    def test_nothing_newer_than_since_exits_1_with_warning_and_no_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, out_dir = root / "home", root / "out"
            # Seed a past record from 2020 and filter with a past --since newer than it
            self._seed_claude_history(home, ts="2020-01-01T00:00:00Z")

            rc, out, err = self.invoke(
                "capture", "--plaintext", "--harness", "claude", "--out", str(out_dir),
                "--user-home", str(home), "--since", "2024-01-01",
            )
            self.assertEqual(rc, 1)
            self.assertEqual(out, "")
            self.assertIn("nothing newer than 2024-01-01", err)
            self.assertIn("0 records", err)
            self.assertFalse((out_dir / "summary.json").exists())

    def test_normal_capture_with_records_exits_0_and_writes_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, out_dir = root / "home", root / "out"
            self._seed_claude_history(home, ts="2026-01-15T10:00:00Z")

            rc, out, err = self.invoke(
                "capture", "--plaintext", "--harness", "claude", "--out", str(out_dir),
                "--user-home", str(home), "--since", "2026-01-01",
            )
            self.assertEqual(rc, 0, err)
            # GRM-02: --plaintext prints the mandatory at-rest warning on stderr (and nothing else)
            self.assertTrue(err.startswith("oss: WARNING: capture stores UNENCRYPTED"), err)
            self.assertEqual(err.count("\n"), 1, err)
            self.assertIn("oss capture (claude, scope=personal, summaries)", out)
            self.assertIn("history.turn: 1 (1 new)", out)
            self.assertTrue((out_dir / "summary.json").is_file())


if __name__ == "__main__":
    unittest.main()
