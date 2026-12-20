"""One representative exit code for every oss subcommand.

0 success, 1 the command ran but failed or did nothing (environment-not-ready is 1; there is no exit 3),
2 usage or validation. help and status have no exit 1.

The doctor/0 row must stay first: later rows join agents, and `oss doctor` with no --agent then checks them.
"""
import contextlib
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402
from _localkey_isolation import setUpModule, tearDownModule  # noqa: E402,F401


def _row(cmd, code, argv, needle, before=None, cm=None):
    return (cmd, code, argv, needle, before, cm)


@contextlib.contextmanager
def _list_returns(rows):
    with mock.patch("oss.sync.store.StoreClient.list", return_value=rows):
        yield


@contextlib.contextmanager
def _list_down():
    from oss.sync.store import StoreError
    with mock.patch("oss.sync.store.StoreClient.list", side_effect=StoreError(503, "down", "list")):
        yield


@contextlib.contextmanager
def _smoke(ok):
    with mock.patch("oss.installer.install_wheel"), \
         mock.patch("oss.installer.activate"), \
         mock.patch("oss.installer._smoke", return_value=ok):
        yield


@contextlib.contextmanager
def _install_step_fails():
    result = subprocess.CompletedProcess([], 1, stdout="", stderr="uv failed")
    with mock.patch("oss.installer.shutil.which", return_value="/fake/uv"), \
         mock.patch("oss.installer.subprocess.run", return_value=result):
        yield


@contextlib.contextmanager
def _release(download=0, wheel=False, sums=False, matching=True, attestation=0, gh_after_download=True):
    def run(argv, **_kwargs):
        if argv[1:3] == ["release", "download"]:
            if not download:
                dest = Path(argv[argv.index("--dir") + 1])
                name = "oss_client-1.2.3-py3-none-any.whl"
                if wheel:
                    (dest / name).write_bytes(b"fake wheel")
                if sums:
                    digest = hashlib.sha256(b"fake wheel").hexdigest() if matching else "0" * 64
                    (dest / "SHA256SUMS").write_text(f"{digest}  {name}\n", encoding="utf-8")
            return subprocess.CompletedProcess(argv, download, stdout="", stderr="network down")
        return subprocess.CompletedProcess(argv, attestation, stdout="", stderr="attestation mismatch")
    gh_paths = ["/fake/gh", "/fake/gh" if gh_after_download else None]
    with mock.patch("oss.installer.shutil.which", side_effect=gh_paths), \
         mock.patch("oss.installer.subprocess.run", side_effect=run):
        yield


@contextlib.contextmanager
def _rollback_target_fails():
    from oss import installer
    installer._save_state({"current": "1.2.3", "previous": ["1.2.2"]})
    with mock.patch("oss.installer.activate"), mock.patch("oss.installer._smoke", return_value=False):
        yield


class ExitCodeTable(Env):
    def test_representative_exit_per_code(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Exit codes", readme)
        self.assertIn("There is no exit 3", readme)
        self.assertIn("`oss update` and `oss self-install`", readme)

        root = self.root
        dc, uh = str(self.cfg), str(self.uhome)
        scope = "team_0123456789abcdef"
        store_cfg = root / "store.json"
        key = root / "store.key"
        key.write_text("abk_synthetic\n", encoding="utf-8")
        store_cfg.write_text(json.dumps({
            "store_api": "https://store.invalid",
            "store_key_file": str(key),
            "tenant": "qa",
            "socket": str(root / "no-store.sock"),
        }), encoding="utf-8")
        cap_home = root / "cap-home"
        empty_home = root / "empty-home"
        empty_home.mkdir()
        cap_out = root / "cap-out"
        empty_out = root / "empty-out"
        ws = root / "ws"
        ws.mkdir()
        empty_in = root / "empty-in"
        empty_in.mkdir()
        push_ok = root / "push-ok" / "personal"
        push_ok.mkdir(parents=True)
        push_empty = root / "push-empty"
        push_empty.mkdir()
        wheel = str(root / "oss_client-1.2.3-py3-none-any.whl")
        Path(wheel).write_bytes(b"fake wheel")
        store_flags = ("--daemon-config", str(store_cfg), "--scope")

        def seed_history():
            proj = cap_home / ".claude" / "projects" / "-tmp-demo"
            proj.mkdir(parents=True, exist_ok=True)
            (proj / "ses-demo.jsonl").write_text(json.dumps({
                "type": "user",
                "timestamp": "2026-01-15T10:00:00Z",
                "sessionId": "ses-demo",
                "message": {"role": "user", "content": "check deployment status"},
            }) + "\n", encoding="utf-8")

        def join_claude():
            rc, out, err = self.join("claude", "lane-c", "--workspace", str(root / "cws"))
            self.assertEqual(rc, 0, out + err)

        def join_bye():
            rc, out, err = self.join("opencode", "lane-bye", "--session", "ses_bye",
                                     "--workspace", str(root / "bye"))
            self.assertEqual(rc, 0, out + err)

        rows = [
            # doctor with zero agents exits 1 (GRM-74: no agents is a warn, and it names the next command). Keep this first.
            _row("doctor", 1, ("doctor",), "no agents joined"),
            _row("doctor", 1, ("doctor", "--agent", "lane-missing"), "no agent.json"),
            _row("doctor", 2, ("doctor", "--agent", "agent_name"), "placeholder"),
            _row("help", 0, ("--help",), "No separate exit 3"),
            _row("help", 2, ("help", "no-such-topic"), "invalid choice"),
            _row("status", 0, ("status",), "No agents joined on this machine. Next: oss join"),
            _row("status", 2, ("status", "--bogus"), "unrecognized arguments"),
            _row("join", 0, ("join", "--harness", "opencode", "--agent", "lane-ok", "--session", "ses_ok",
                             "--workspace", str(root / "ok"), "--daemon-config", dc, "--user-home", uh),
                 "oss join lane-ok"),
            _row("doctor", 0, ("doctor", "--agent", "lane-ok"), "result: green"),
            _row("join", 1, ("join", "--harness", "opencode", "--agent", "hand-wired", "--session", "s",
                             "--daemon-config", dc, "--user-home", uh),
                 "wired by hand"),
            _row("join", 2, ("join", "--harness", "opencode", "--agent", "lane-nosess",
                             "--daemon-config", dc, "--user-home", uh),
                 "needs --session"),
            _row("leave", 0, ("leave", "--agent", "lane-bye"), "removed", before=join_bye),
            _row("leave", 1, ("leave", "--agent", "not-joined"), "not joined"),
            _row("leave", 2, ("leave", "--agent", " "), "--agent needs a name"),
            _row("run", 0, ("run", "--harness", "claude", "--agent", "lane-c", "--print"), "claude",
                 before=join_claude),
            _row("run", 1, ("run", "--harness", "claude", "--agent", "not-joined"), "not joined"),
            _row("run", 2, ("run", "--harness", "codex", "--agent", "lane-c", "--print"),
                 "joined as claude, not codex", before=join_claude),
            _row("capture", 0, ("capture", "--harness", "claude", "--out", str(cap_out),
                                "--user-home", str(cap_home), "--since", "2026-01-01"),
                 "history.turn", before=seed_history),
            _row("capture", 1, ("capture", "--harness", "claude", "--out", str(empty_out),
                                "--user-home", str(empty_home)),
                 "0 records"),
            _row("capture", 2, ("capture", "--harness", "claude", "--out", str(root / "bad-since"),
                                "--user-home", str(empty_home), "--since", "not-a-date"),
                 "cannot parse"),
            _row("hydrate", 0, ("hydrate", "--harness", "claude", "--workspace", str(ws), "--remove"),
                 "no block found"),
            _row("hydrate", 1, ("hydrate", "--harness", "claude", "--workspace", str(ws), "--in", str(empty_in)),
                 "no capture data"),
            _row("hydrate", 2, ("hydrate", "--harness", "claude", "--workspace", str(ws)),
                 "no such directory"),
            _row("push", 0, ("push", *store_flags, scope, "--in", str(root / "push-ok")),
                 "0 uploaded", cm=lambda: _list_returns([])),
            _row("push", 1, ("push", *store_flags, scope, "--in", str(push_empty)),
                 "nothing to push"),
            _row("push", 2, ("push", *store_flags, "nope", "--in", str(push_empty)),
                 "--scope must be"),
            _row("pull", 0, ("pull", *store_flags, scope, "--out", str(root / "pull-ok")),
                 "0 written", cm=lambda: _list_returns([])),
            _row("pull", 1, ("pull", *store_flags, scope, "--out", str(root / "pull-down")),
                 "HTTP 503", cm=_list_down),
            _row("pull", 2, ("pull", *store_flags, "nope", "--out", str(root / "pull-bad")),
                 "--scope must be"),
            _row("update", 0, ("update", "--pin", "9.9.9"), "pinned to 9.9.9"),
            _row("update", 1, ("update", "--rollback"), "nothing to roll back"),
            _row("update", 2, ("update", "--bogus"), "unrecognized arguments"),
            _row("self-install", 0, ("self-install", "--wheel", wheel), "installed", cm=lambda: _smoke(True)),
            _row("self-install", 1, ("self-install", "--wheel", wheel), "smoke test failed", cm=lambda: _smoke(False)),
            _row("self-install", 2, ("self-install",), "required: --wheel"),
        ]
        self.assertEqual(rows[0][:2], ("doctor", 1))
        seen = set()
        for cmd, code, argv, needle, before, cm in rows:
            seen.add((cmd, code))
            with self.subTest(cmd=cmd, code=code):
                if before:
                    before()
                with (cm() if cm else contextlib.nullcontext()):
                    rc, out, err = self.run_cli(*argv)
                blob = out + err
                self.assertEqual(rc, code, blob)
                if needle:
                    self.assertIn(needle, blob)
        for cmd in ("help", "status"):
            self.assertIn((cmd, 0), seen)
            self.assertIn((cmd, 2), seen)
            self.assertNotIn((cmd, 1), seen)
        for cmd in ("join", "leave", "doctor", "run", "capture", "hydrate", "push", "pull", "update", "self-install"):
            for code in (0, 1, 2):
                self.assertIn((cmd, code), seen)

    def test_installer_error_exit_codes(self):
        wheel = self.root / "oss_client-1.2.3-py3-none-any.whl"
        wheel.write_bytes(b"fake wheel")
        missing = self.root / "missing" / wheel.name
        bad = self.root / "not-a-wheel.whl"
        rows = [
            ("bad wheel name", 2, ("self-install", "--wheel", str(bad)), "does not look like", contextlib.nullcontext),
            ("missing wheel path", 2, ("update", "--from", str(missing)), "does not look like", contextlib.nullcontext),
            ("missing uv", 1, ("self-install", "--wheel", str(wheel)), "uv is required",
             lambda: mock.patch("oss.installer.shutil.which", return_value=None)),
            ("install step failed", 1, ("self-install", "--wheel", str(wheel)), "install step failed", _install_step_fails),
            ("missing gh", 1, ("update",), "gh is required",
             lambda: mock.patch("oss.installer.shutil.which", return_value=None)),
            ("network failed", 1, ("update",), "release download failed", lambda: _release(download=1)),
            ("no single wheel", 1, ("update",), "no single wheel", _release),
            ("missing checksums", 1, ("update",), "no SHA256SUMS", lambda: _release(wheel=True)),
            ("checksum mismatch", 1, ("update",), "sha256 mismatch", lambda: _release(wheel=True, sums=True, matching=False)),
            ("attested verification failed", 1, ("update",),
             "attestation verification failed for dwinter3/oss-client; not installing",
             lambda: _release(wheel=True, sums=True, attestation=1)),
            ("install smoke failed", 1, ("self-install", "--wheel", str(wheel)), "smoke test failed", lambda: _smoke(False)),
            ("update smoke failed", 1, ("update", "--from", str(wheel)), "rolled back", lambda: _smoke(False)),
            ("nothing to roll back", 1, ("update", "--rollback"), "nothing to roll back", contextlib.nullcontext),
            ("rollback smoke failed", 1, ("update", "--rollback"), "staying on current", _rollback_target_fails),
        ]
        for name, code, argv, needle, cm in rows:
            with self.subTest(path=name), cm():
                rc, out, err = self.run_cli(*argv)
            self.assertEqual(rc, code, out + err)
            self.assertIn(needle, out + err)


class AttestationGateTests(Env):
    def _update(self, repo="dwinter3/oss-client", attestation=0, matching=True, gh_after_download=True):
        with _release(wheel=True, sums=True, matching=matching, attestation=attestation,
                      gh_after_download=gh_after_download), \
             mock.patch("oss.installer.install_wheel") as install, \
             mock.patch("oss.installer.switch", return_value=0) as switch:
            rc, out, err = self.run_cli("update", "--repo", repo)
        return rc, out, err, install, switch

    def test_attested_repo_passes_and_installs(self):
        rc, out, _err, install, switch = self._update()
        self.assertEqual(rc, 0, out)
        self.assertIn("attestation: verified", out)
        install.assert_called_once()
        switch.assert_called_once_with("1.2.3")

    def test_attested_repo_failure_installs_nothing_and_preserves_shim(self):
        shim = self.ossh / "bin" / "oss-shim"
        before = shim.read_bytes()
        seeded = sorted(p.name for p in (self.ossh / "versions").glob("*"))
        rc, _out, err, install, switch = self._update(attestation=1)
        self.assertEqual(rc, 1, err)
        self.assertIn("attestation verification failed for dwinter3/oss-client; not installing", err)
        install.assert_not_called()
        switch.assert_not_called()
        self.assertEqual(shim.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in (self.ossh / "versions").glob("*")), seeded)   # nothing new under versions/

    def test_unattested_repo_warns_and_continues(self):
        rc, _out, err, install, switch = self._update(repo="example/no-attest", attestation=1)
        self.assertEqual(rc, 0, err)
        self.assertIn("attestation: not verifiable for example/no-attest (sha256 verified); continuing without provenance", err)
        install.assert_called_once()
        switch.assert_called_once_with("1.2.3")

    def test_missing_gh_at_provenance_step_warns_and_continues(self):
        rc, _out, err, install, switch = self._update(gh_after_download=False)
        self.assertEqual(rc, 0, err)
        self.assertIn("gh not found; skipping attestation check (sha256 verified). Install gh to verify provenance", err)
        install.assert_called_once()
        switch.assert_called_once_with("1.2.3")

    def test_checksum_mismatch_fails_in_every_attestation_mode(self):
        for repo, gh_after_download in (("dwinter3/oss-client", True), ("example/no-attest", True),
                                        ("dwinter3/oss-client", False)):
            with self.subTest(repo=repo, gh_after_download=gh_after_download):
                rc, _out, err, install, switch = self._update(repo=repo, matching=False,
                                                              gh_after_download=gh_after_download)
                self.assertEqual(rc, 1, err)
                self.assertIn("sha256 mismatch", err)
                install.assert_not_called()
                switch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
