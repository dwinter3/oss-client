"""Version flip, rollback and wheel checks, with fake version directories (no uv, no network)."""
import argparse, contextlib, io, json, os, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import installer, paths  # noqa: E402

REAL_DOWNLOAD = installer._download   # the read-only tests patch the module attribute, so keep the real one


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


class ReadOnlyUpdateTests(unittest.TestCase):
    """`oss update --check` and `--dry-run`: report, never write. The network (gh) is faked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "oss"
        os.environ["OSS_HOME"] = str(self.home)
        self.addCleanup(lambda: os.environ.pop("OSS_HOME", None))
        self.forbid = {}
        for name in ("install_wheel", "activate", "_flip", "_save_state", "switch", "_download"):
            m = mock.patch.object(installer, name, side_effect=AssertionError(f"{name} must not run in a read-only update"))
            self.forbid[name] = m.start()
            self.addCleanup(m.stop)

    def args(self, **kw):
        base = dict(rollback=False, pin=None, unpin=False, source=None, tag=None, repo="x/y", check=False, dry_run=False)
        base.update(kw)
        return argparse.Namespace(**base)

    def installed(self, current="0.1.4", previous=("0.1.3",), pin=None):
        for v in {current, *previous}:
            fake_version(self.home, v)
            (self.home / "versions" / v / ".complete").write_text(v + "\n")
        v = self.home / "versions" / current / "venv"
        for name in ("oss", "oss-shim"):
            (self.home / "bin").mkdir(exist_ok=True)
            (self.home / "bin" / name).symlink_to(v / "bin" / name)
        (self.home / "state.json").write_text(json.dumps({"current": current, "previous": list(previous)}))
        if pin:
            (self.home / "pin").write_text(pin + "\n")

    def snapshot(self):
        out = {}
        if self.home.exists():
            for p in sorted(self.home.rglob("*")):
                st = p.lstat()
                out[str(p)] = (st.st_mode, st.st_size, st.st_mtime_ns, os.readlink(p) if p.is_symlink() else None)
        return out

    def release(self, tag="v0.1.5", assets=("oss_client-0.1.5-py3-none-any.whl", "SHA256SUMS")):
        v = tag.lstrip("v")
        return mock.patch.object(installer, "_release_info", return_value={"tag": tag, "version": v, "assets": list(assets)})

    def run_update(self, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = installer.update(self.args(**kw))
        return rc, out.getvalue(), err.getvalue()

    # ---------------------------------------------------------------- --check
    def test_check_reports_installed_stable_latest_and_exit_codes(self):
        self.installed("0.1.4")
        cases = [("v0.1.4", 0, "up to date"), ("v0.1.5", 1, "UPDATE AVAILABLE 0.1.4 -> 0.1.5"), ("v0.1.3", 0, "ahead of the release")]
        for tag, want, text in cases:
            with self.subTest(tag=tag), self.release(tag):
                rc, out, _ = self.run_update(check=True)
                self.assertEqual(rc, want)
                self.assertIn(text, out)
                self.assertIn(f"installed (this oss): {installer.__version__}", out)
                self.assertIn("stable (active symlinks): 0.1.4", out)
                self.assertIn(f"latest release (x/y): {tag}", out)
                self.assertIn("previous (for --rollback): 0.1.3", out)

    def test_check_when_the_release_cannot_be_read_exits_2(self):
        self.installed()
        with mock.patch.object(installer, "_release_info", side_effect=installer.ReleaseLookupError("offline")):
            rc, out, err = self.run_update(check=True)
        self.assertEqual(rc, 2)
        self.assertIn("offline", err)
        self.assertIn("could not check", out)
        self.assertIn("stable (active symlinks): 0.1.4", out)   # the local half is still reported

    def test_check_shows_a_pin_and_still_reports_the_update(self):
        self.installed("0.1.4", pin="0.1.4")
        with self.release("v0.1.5"):
            rc, out, _ = self.run_update(check=True)
        self.assertEqual(rc, 1)
        self.assertIn("pinned: 0.1.4", out)
        self.assertIn("will not apply it", out)

    def test_check_without_any_install_still_works(self):
        with self.release("v9.9.9"):
            rc, out, _ = self.run_update(check=True)
        self.assertEqual(rc, 1)
        self.assertIn("stable (active symlinks): none", out)

    # ---------------------------------------------------------------- --dry-run
    def test_dry_run_upgrade_lists_download_verify_install_flip_and_prune(self):
        self.installed("0.1.4", previous=("0.1.3", "0.1.2", "0.1.1", "0.1.0"))
        with self.release("v0.1.5"):
            rc, out, _ = self.run_update(dry_run=True)
        self.assertEqual(rc, 0)
        for want in ("upgrade: 0.1.4 -> 0.1.5", "would download oss_client-0.1.5-py3-none-any.whl and SHA256SUMS from x/y release v0.1.5",
                     "sha256 must equal its SHA256SUMS entry", "gh attestation verify --repo x/y", "versions/0.1.5/venv",
                     str(self.home / "bin" / "oss-shim"), str(self.home / "marketplace"), "smoke test", "remove old versions: "):
            self.assertIn(want, out)
        self.assertNotIn("DOWNGRADE", out)

    def test_dry_run_downgrade_warns_and_tag_without_v_is_normalised(self):
        self.installed("0.1.4")
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=json.dumps(
            {"tagName": "v0.1.3", "assets": [{"name": "oss_client-0.1.3-py3-none-any.whl"}, {"name": "SHA256SUMS"}]}), stderr=""))
        with mock.patch.object(installer.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(installer.subprocess, "run", run):
            rc, out, _ = self.run_update(dry_run=True, tag="0.1.3")
        self.assertEqual(rc, 0)
        self.assertIn("WARNING: this is a DOWNGRADE, stable 0.1.4 -> 0.1.3", out)
        argv = run.call_args.args[0]
        self.assertEqual(argv[1:4], ["release", "view", "v0.1.3"])     # `--tag 0.1.3` means the release v0.1.3
        self.assertEqual(run.call_count, 1)                            # gh release view only: no download, no verify

    def test_dry_run_same_version_changes_nothing(self):
        self.installed("0.1.4")
        with self.release("v0.1.4", ("oss_client-0.1.4-py3-none-any.whl", "SHA256SUMS")):
            rc, out, _ = self.run_update(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertIn("already the stable version", out)

    def test_dry_run_refuses_a_release_that_update_would_refuse(self):
        self.installed("0.1.4")
        for assets in (("oss_client-0.1.5-py3-none-any.whl",), ("SHA256SUMS",), ("oss_client-0.1.5-a.whl", "oss_client-0.1.5-b.whl", "SHA256SUMS")):
            with self.subTest(assets=assets), self.release("v0.1.5", assets):
                rc, _, err = self.run_update(dry_run=True)
                self.assertEqual(rc, 1)
                self.assertIn("would be refused", err)

    def test_dry_run_missing_release_and_missing_local_wheel_fail_clearly(self):
        self.installed()
        with mock.patch.object(installer, "_release_info", side_effect=installer.ReleaseLookupError("release v9 not found")):
            rc, _, err = self.run_update(dry_run=True, tag="9")
        self.assertEqual((rc, "not found" in err), (1, True))
        rc, _, err = self.run_update(dry_run=True, source=str(Path(self.tmp.name) / "nope.whl"))
        self.assertEqual((rc, "no such file" in err), (1, True))

    def test_dry_run_from_a_local_wheel_and_rollback_and_pin(self):
        self.installed("0.1.4")
        wheel = Path(self.tmp.name) / "oss_client-0.2.0-py3-none-any.whl"
        wheel.write_bytes(b"w")
        rc, out, _ = self.run_update(dry_run=True, source=str(wheel))
        self.assertEqual(rc, 0)
        self.assertIn("local wheel", out)
        self.assertIn("0.1.4 -> 0.2.0", out)
        rc, out, _ = self.run_update(dry_run=True, rollback=True)
        self.assertIn("0.1.4 -> 0.1.3", out)
        (self.home / "pin").write_text("0.1.4\n")
        with self.release():
            rc, out, _ = self.run_update(dry_run=True)
        self.assertIn("pinned to 0.1.4", out)

    # ---------------------------------------------------------------- no writes, ever
    def test_neither_mode_writes_to_disk_or_flips_symlinks(self):
        self.installed("0.1.4", pin="0.1.4")
        wheel = Path(self.tmp.name) / "oss_client-0.2.0-py3-none-any.whl"
        wheel.write_bytes(b"w")
        before = self.snapshot()
        runs = [dict(check=True), dict(dry_run=True), dict(dry_run=True, tag="v0.1.5"), dict(dry_run=True, source=str(wheel)),
                dict(dry_run=True, rollback=True), dict(check=True, dry_run=True)]
        for kw in runs:
            with self.subTest(kw=kw), self.release("v0.1.5"):
                self.run_update(**kw)
                self.assertEqual(self.snapshot(), before)
        for name, m in self.forbid.items():
            m.assert_not_called()

    def test_nothing_is_created_when_oss_home_does_not_exist(self):
        for kw in (dict(check=True), dict(dry_run=True)):
            with self.subTest(kw=kw), self.release("v0.1.5"):
                self.run_update(**kw)
                self.assertFalse(self.home.exists())

    def test_check_and_dry_run_refuse_to_combine_with_commands_that_write(self):
        self.installed()
        for kw in (dict(check=True, pin="1.0"), dict(dry_run=True, unpin=True), dict(dry_run=True, pin="1.0"), dict(check=True, rollback=True)):
            with self.subTest(kw=kw), self.release():
                rc, _, err = self.run_update(**kw)
                self.assertEqual(rc, 2)
                self.assertIn("read-only", err)
        self.assertFalse((self.home / "pin").exists())

    def test_gh_missing_is_reported_not_crashed(self):
        self.installed()
        with mock.patch.object(installer.shutil, "which", return_value=None):
            rc, _, err = self.run_update(check=True)
        self.assertEqual(rc, 2)
        self.assertIn("gh is not installed", err)

    def test_cli_wiring_and_documented_exit_codes(self):
        from oss import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["update", "--help"])
        text = " ".join(out.getvalue().split())
        for want in ("--check", "--dry-run", "0 up to date", "1 update available", "2 could not check"):
            self.assertIn(want, text)
        self.installed("0.1.4")
        with self.release("v0.1.5"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["update", "--check"]), 1)
            self.assertEqual(cli.main(["update", "--dry-run", "--tag", "0.1.5"]), 0)

    # ---------------------------------------------------------------- verification is unchanged
    def test_download_still_refuses_a_checksum_mismatch_and_uses_the_v_tag(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            if argv[1:3] == ["release", "download"]:
                d = Path(argv[argv.index("--dir") + 1])
                (d / "oss_client-0.1.5-py3-none-any.whl").write_bytes(b"wheel")
                (d / "SHA256SUMS").write_text("0" * 64 + "  oss_client-0.1.5-py3-none-any.whl\n")
            return mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(installer.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(installer.subprocess, "run", fake_run), \
                tempfile.TemporaryDirectory() as td, self.assertRaises(SystemExit) as e:
            REAL_DOWNLOAD("x/y", "0.1.5", td)
        self.assertIn("sha256 mismatch", str(e.exception))
        self.assertEqual(calls[0][calls[0].index("download") + 1], "v0.1.5")


if __name__ == "__main__":
    unittest.main()
