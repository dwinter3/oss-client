"""GRM-40: hydrate shares push's default capture directory."""
import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402
from oss.sync import capture  # noqa: E402
from test_sync import claude_home  # noqa: E402


class HydrateDefaultInputTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        env = mock.patch.dict(os.environ, {"OSS_HOME": str(self.root / "oss-home")})
        env.start()
        self.addCleanup(env.stop)
        self.workspace = self.root / "target"
        self.workspace.mkdir()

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

    def capture_to(self, indir):
        home, captured_workspace = claude_home(self.root)
        capture.capture("claude", indir, user_home=home, workspace=captured_workspace)

    def hydrate_args(self):
        return ("hydrate", "--harness", "codex", "--workspace", str(self.workspace))

    def test_omitted_in_uses_push_default(self):
        self.capture_to(self.root / "oss-home" / "context")
        rc, out, err = self.invoke(*self.hydrate_args())
        self.assertEqual(rc, 0, err)
        self.assertIn(": written;", out)
        self.assertIn("Uses tabs, not spaces.", (self.workspace / "AGENTS.md").read_text())

    def test_explicit_in_is_unchanged(self):
        explicit = self.root / "explicit"
        self.capture_to(explicit)
        rc, out, err = self.invoke(*self.hydrate_args(), "--in", str(explicit))
        self.assertEqual(rc, 0, err)
        self.assertIn(": written;", out)
        self.assertTrue((self.workspace / "AGENTS.md").is_file())

    def test_help_documents_default(self):
        rc, out, err = self.invoke("hydrate", "--help")
        self.assertEqual(rc, 0, err)
        self.assertIn("directory written by `oss capture` (default ~/.oss/context)", " ".join(out.split()))

    def test_missing_default_keeps_missing_input_exit_2(self):
        default = self.root / "oss-home" / "context"
        rc, out, err = self.invoke(*self.hydrate_args())
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn(f"--in {default}: no such directory", err)
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_empty_default_keeps_empty_capture_exit_1(self):
        default = self.root / "oss-home" / "context"
        default.mkdir(parents=True)
        rc, out, err = self.invoke(*self.hydrate_args())
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn(f"no capture data found in {default}", err)
        self.assertEqual(list(self.workspace.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
