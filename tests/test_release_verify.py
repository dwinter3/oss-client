"""REL-PIPE-01: `oss update` verifies a release with cosign (public key built into the client) and the SHA256SUMS it signs. No network: a fake
`gh` serves a fixture release directory and a fake `cosign` (tests/fakecosign.py) checks signatures. Every failure is exit 1 and installs nothing."""
import argparse, contextlib, hashlib, os, stat, subprocess, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import installer  # noqa: E402

HERE = Path(__file__).resolve().parent
KEY = "-----BEGIN PUBLIC KEY-----\nTRUSTED-KEY-AAAA\n-----END PUBLIC KEY-----\n"
OTHER_KEY = "-----BEGIN PUBLIC KEY-----\nSOME-OTHER-KEY-BBBB\n-----END PUBLIC KEY-----\n"
WHEEL = "oss_client-9.9.9-py3-none-any.whl"
WHEEL_BYTES = b"not really a wheel"


def mac(keytext, blob):
    return hashlib.sha256(keytext.encode() + b"\0" + blob).hexdigest()


class Release(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.rel, self.bin, self.dest = t / "release", t / "bin", t / "dest"
        for d in (self.rel, self.bin, self.dest):
            d.mkdir()
        self.log = t / "cosign.log"
        self.log.write_text("")
        (self.bin / "cosign").write_text(f"#!{sys.executable}\n" + (HERE / "fakecosign.py").read_text().split("\n", 1)[1])
        (self.bin / "gh").write_text(f"#!{sys.executable}\n" + GH)
        for f in ("cosign", "gh"):
            (self.bin / f).chmod(0o755)
        self.key = t / "release_key.pub"
        self.key.write_text(KEY)
        env = {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "FAKE_COSIGN_LOG": str(self.log), "FAKE_RELEASE": str(self.rel)}
        self.addCleanup(self._restore, {k: os.environ.get(k) for k in env})
        os.environ.update(env)
        patcher = mock.patch.object(installer, "RELEASE_KEY", self.key)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.publish()

    @staticmethod
    def _restore(old):
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def publish(self, wheel=WHEEL_BYTES, signed_with=KEY, listed=WHEEL, sums_text=None, sign=True, sums=True):
        """Write a release into the fixture dir: the wheel, SHA256SUMS listing `wheel`'s digest under `listed`, and a signature."""
        for f in self.rel.iterdir():
            f.unlink()
        (self.rel / WHEEL).write_bytes(wheel)
        text = sums_text if sums_text is not None else f"{hashlib.sha256(WHEEL_BYTES).hexdigest()}  {listed}\n"
        if sums:
            (self.rel / "SHA256SUMS").write_text(text)
            if sign:
                (self.rel / "SHA256SUMS.sig").write_text(mac(signed_with, text.encode()) + "\n")

    def download(self):
        return installer._download("o/r", None, self.dest)

    def fails(self, needle):
        with self.assertRaises(SystemExit) as cm:
            self.download()
        self.assertIn(needle, str(cm.exception))
        self.assertIn("oss:", str(cm.exception))
        return str(cm.exception)

    def cosign_calls(self):
        return [ln for ln in self.log.read_text().splitlines() if ln]

    # ---- accepted
    def test_a_good_release_verifies_and_returns_the_wheel(self):
        w = self.download()
        self.assertEqual(w.name, WHEEL)
        calls = self.cosign_calls()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith(f"verify-blob --key {self.key} --signature {self.dest / 'SHA256SUMS.sig'} --insecure-ignore-tlog=true"))
        self.assertTrue(calls[0].endswith(str(self.dest / "SHA256SUMS")))

    # ---- refused, each one fail closed
    def test_a_bad_signature_is_refused(self):
        (self.rel / "SHA256SUMS.sig").write_text("0" * 64 + "\n")
        self.fails("signature does not verify")

    def test_a_missing_signature_is_refused_before_cosign_runs(self):
        self.publish(sign=False)
        self.fails("no SHA256SUMS.sig")
        self.assertEqual(self.cosign_calls(), [])

    def test_a_signature_by_the_wrong_key_is_refused(self):
        self.publish(signed_with=OTHER_KEY)
        self.fails("signature does not verify")

    def test_a_checksum_mismatch_is_refused_even_when_the_signature_is_good(self):
        self.publish(wheel=b"a different wheel")           # SHA256SUMS (signed) still lists the original digest
        self.fails("sha256 mismatch")
        self.assertEqual(len(self.cosign_calls()), 1)      # the signature was checked first

    def test_sums_changed_after_signing_are_refused(self):
        text = (self.rel / "SHA256SUMS").read_text()
        sig = (self.rel / "SHA256SUMS.sig").read_text()
        (self.rel / "SHA256SUMS").write_text(text.replace("0", "1", 1) if "0" in text else text + "x")
        (self.rel / "SHA256SUMS.sig").write_text(sig)
        self.fails("signature does not verify")

    def test_a_wheel_the_signed_sums_do_not_list_is_refused(self):
        self.publish(listed="oss_client-0.0.1-py3-none-any.whl")
        self.fails("sha256 mismatch")

    def test_malformed_signed_sums_are_refused(self):
        for text in ("not a checksum line\n", f"{'a' * 64}  ../../etc/passwd\n", f"{'a' * 64}  {WHEEL}\n{'b' * 64}  {WHEEL}\n"):
            with self.subTest(text=text[:30]):
                self.publish(sums_text=text)
                self.fails("SHA256SUMS is malformed")

    def test_no_sums_file_is_refused(self):
        self.publish(sums=False)
        self.fails("no SHA256SUMS")

    def test_no_cosign_on_the_machine_is_refused(self):
        (self.bin / "cosign").unlink()
        with mock.patch.dict(os.environ, {"PATH": f"{self.bin}"}):                # gh still found; cosign not
            self.fails("cosign is required")

    def test_a_client_without_a_release_key_refuses(self):
        for content in (None, "", "garbage without a key block"):
            with self.subTest(content=content):
                if content is None:
                    self.key.unlink(missing_ok=True)
                else:
                    self.key.write_text(content)
                self.fails("no release public key")
                self.assertEqual(self.cosign_calls(), [])

    def test_cosign_that_cannot_run_is_a_refusal_not_a_pass(self):
        real = subprocess.run
        def boom(argv, **kw):
            if "verify-blob" in argv:
                raise OSError("exec format error")
            return real(argv, **kw)
        with mock.patch("oss.installer.subprocess.run", side_effect=boom):
            self.fails("cosign could not run")

    # ---- the update command installs nothing on any refusal
    def test_update_never_reaches_install_when_verification_fails(self):
        a = argparse.Namespace(pin=None, unpin=False, rollback=False, source=None, tag=None, repo="o/r")
        for name, setup in (("bad sig", lambda: (self.rel / "SHA256SUMS.sig").write_text("0" * 64 + "\n")),
                            ("no sig", lambda: self.publish(sign=False)),
                            ("wrong key", lambda: self.publish(signed_with=OTHER_KEY)),
                            ("mismatch", lambda: self.publish(wheel=b"other"))):
            with self.subTest(name), mock.patch("oss.installer.install_wheel") as inst, mock.patch("oss.installer.switch") as sw, \
                    mock.patch.object(installer.paths, "home", return_value=Path(self.tmp.name) / "home"):
                self.publish()
                setup()
                with self.assertRaises(SystemExit):
                    installer.update(a)
                inst.assert_not_called()
                sw.assert_not_called()

    def test_update_installs_after_a_good_verification(self):
        a = argparse.Namespace(pin=None, unpin=False, rollback=False, source=None, tag=None, repo="o/r")
        with mock.patch("oss.installer.install_wheel") as inst, mock.patch("oss.installer.switch", return_value=0) as sw, \
                mock.patch.object(installer.paths, "home", return_value=Path(self.tmp.name) / "home"):
            self.assertEqual(installer.update(a), 0)
            inst.assert_called_once()
            sw.assert_called_once_with("9.9.9")

    def test_the_readme_verifies_with_cosign_not_gh_attestation(self):
        readme = (HERE.parent / "README.md").read_text()
        self.assertIn("cosign verify-blob --key release_key.pub --signature SHA256SUMS.sig --insecure-ignore-tlog=true SHA256SUMS", readme)
        self.assertIn("shasum -a 256 -c SHA256SUMS", readme)
        self.assertLess(readme.index("cosign verify-blob"), readme.index("shasum -a 256 -c SHA256SUMS"))     # signature first, then the checksum
        self.assertNotIn("gh attestation verify", readme)

    def test_the_old_attestation_check_is_gone(self):
        src = Path(installer.__file__).read_text()
        self.assertNotIn("attestation", src)
        self.assertNotIn("gh\", \"attestation", src)


GH = '''
import os, shutil, sys
a = sys.argv[1:]
if a[:2] != ["release", "download"]:
    sys.exit("fakegh: only release download")
dest = a[a.index("--dir") + 1]
pats = [a[i + 1] for i, x in enumerate(a) if x == "--pattern"]
import fnmatch
for f in os.listdir(os.environ["FAKE_RELEASE"]):
    if any(fnmatch.fnmatch(f, p) for p in pats):
        shutil.copy(os.path.join(os.environ["FAKE_RELEASE"], f), dest)
'''

if __name__ == "__main__":
    unittest.main()
