"""Version flip, rollback and wheel checks, with fake version directories (no uv, no network)."""
import argparse, contextlib, io, json, os, sys, tempfile, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import installer, paths  # noqa: E402


def fake_version(home, v, smoke_ok=True):
    venv = home / "versions" / v / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "lib" / "python3.13" / "site-packages" / "oss" / "marketplace").mkdir(parents=True)
    (venv / "bin" / "oss").write_text(f'#!/bin/sh\n{"echo oss " + v if smoke_ok else "exit 1"}\n')
    (venv / "bin" / "oss-shim").write_text("#!/bin/sh\nexit 2\n")
    for f in ("oss", "oss-shim"):
        (venv / "bin" / f).chmod(0o755)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "oss"
        os.environ["OSS_HOME"] = str(self.home)
        self.addCleanup(lambda: os.environ.pop("OSS_HOME", None))

    def args(self, **kw):
        base = dict(rollback=False, pin=None, unpin=False, source=None, tag=None, repo="x/y")
        base.update(kw)
        return argparse.Namespace(**base)

    def current(self):
        return os.path.realpath(self.home / "bin" / "oss").split("/versions/")[1].split("/")[0]

    def test_wheel_version(self):
        wheel = Path(self.tmp.name) / "oss_client-1.4.2-py3-none-any.whl"
        wheel.write_bytes(b"fake wheel")
        self.assertEqual(installer.wheel_version(wheel), "1.4.2")
        with self.assertRaises(installer.UsageError):
            installer.wheel_version("evil-1.0.whl")

    def test_switch_then_rollback(self):
        fake_version(self.home, "1.0.0")
        fake_version(self.home, "1.1.0")
        installer.activate("1.0.0")
        installer._save_state({"current": "1.0.0", "previous": []})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(installer.switch("1.1.0"), 0)
            self.assertEqual(self.current(), "1.1.0")
            self.assertEqual(installer._state(), {"current": "1.1.0", "previous": ["1.0.0"]})
            self.assertEqual(installer.update(self.args(rollback=True)), 0)
        self.assertEqual(self.current(), "1.0.0")
        self.assertEqual(installer._state()["current"], "1.0.0")

    def test_failed_smoke_flips_back(self):
        fake_version(self.home, "1.0.0")
        fake_version(self.home, "2.0.0", smoke_ok=False)
        installer.activate("1.0.0")
        installer._save_state({"current": "1.0.0", "previous": []})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(installer.switch("2.0.0"), 1)
        self.assertEqual(self.current(), "1.0.0")
        self.assertEqual(installer._state()["current"], "1.0.0")

    def test_pin_blocks_update(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            installer.update(self.args(pin="1.0.0"))
            installer.update(self.args())
        self.assertIn("pinned to 1.0.0", out.getvalue())


if __name__ == "__main__":
    unittest.main()
