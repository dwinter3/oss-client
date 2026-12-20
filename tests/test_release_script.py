"""REL-PIPE-01: tools/release.sh (dry run and the signing path, with fake uv, cosign and gh) and the release buildspec's shape."""
import hashlib, os, re, subprocess, sys, tempfile, tomllib, unittest  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
TAG = f"v{VERSION}"
PUB = "-----BEGIN PUBLIC KEY-----\nTRUSTED-KEY-AAAA\n-----END PUBLIC KEY-----\n"
TOKEN = "ghp_SYNTHETIC_TOKEN_MUST_NOT_APPEAR"
UV = '''#!/bin/sh
echo "uv $*" >> "$FAKE_LOG"
out=""; while [ $# -gt 0 ]; do [ "$1" = "--out-dir" ] && out=$2; shift; done
printf 'fake wheel bytes' > "$out/oss_client-%s-py3-none-any.whl"
'''
GH = '''#!/bin/sh
echo "gh $*" >> "$FAKE_LOG"
'''


class ReleaseScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = Path(self.tmp.name)
        self.bin, self.out, self.log = t / "bin", t / "out", t / "calls.log"
        self.bin.mkdir()
        self.log.write_text("")
        (self.bin / "uv").write_text(UV.replace("%s", VERSION))
        (self.bin / "gh").write_text(GH)
        (self.bin / "cosign").write_text(f"#!{sys.executable}\n" + (HERE / "fakecosign.py").read_text().split("\n", 1)[1])
        for f in ("uv", "gh", "cosign"):
            (self.bin / f).chmod(0o755)
        self.pub = t / "release_key.pub"
        self.pub.write_text(PUB)
        self.env = {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(t), "FAKE_LOG": str(self.log),
                    "FAKE_COSIGN_LOG": str(self.log), "FAKE_COSIGN_KEYTEXT": PUB, "RELEASE_OUT": str(self.out), "RELEASE_PUBKEY": str(self.pub),
                    "COSIGN_KMS_KEY": "awskms:///alias/oss-release-test", "GH_TOKEN": TOKEN}

    def run_script(self, *args, drop=(), **env):
        e = {k: v for k, v in {**self.env, **env}.items() if k not in drop}
        r = subprocess.run(["sh", str(ROOT / "tools" / "release.sh"), *args], env=e, capture_output=True, text=True, timeout=60)
        self.assertNotIn(TOKEN, r.stdout + r.stderr)
        return r

    def calls(self):
        return [ln.split()[0] for ln in self.log.read_text().splitlines() if ln]

    # ---- dry run
    def test_dry_run_builds_and_writes_sums_but_signs_and_publishes_nothing(self):
        r = self.run_script("--dry-run", drop=("COSIGN_KMS_KEY", "GH_TOKEN", "RELEASE_PUBKEY"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), ["uv"])
        wheel = self.out / f"oss_client-{VERSION}-py3-none-any.whl"
        self.assertEqual((self.out / "SHA256SUMS").read_text(), f"{hashlib.sha256(wheel.read_bytes()).hexdigest()}  {wheel.name}\n")
        self.assertFalse((self.out / "SHA256SUMS.sig").exists())
        self.assertIn("dry run", r.stdout)

    def test_a_dry_run_needs_no_tag_but_a_wrong_one_still_fails(self):
        self.assertEqual(self.run_script("--dry-run").returncode, 0)
        self.assertNotEqual(self.run_script("--dry-run", "--tag", "v0.0.1").returncode, 0)

    # ---- the signing path
    def test_a_release_builds_signs_verifies_then_publishes_in_that_order(self):
        r = self.run_script("--tag", TAG)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.log.read_text().splitlines()
        self.assertEqual([ln.split()[0] for ln in lines], ["uv", "sign-blob", "verify-blob", "gh"])
        sign, verify, gh = lines[1], lines[2], lines[3]
        self.assertIn("--key awskms:///alias/oss-release-test", sign)
        self.assertIn("--tlog-upload=false", sign)
        self.assertIn(f"--key {self.pub}", verify)
        wheel = self.out / f"oss_client-{VERSION}-py3-none-any.whl"
        self.assertTrue(gh.startswith(f"gh release create {TAG} {wheel} {self.out / 'SHA256SUMS'} {self.out / 'SHA256SUMS.sig'} --repo dwinter3/oss-client"))
        self.assertTrue((self.out / "SHA256SUMS.sig").read_text().strip())

    def test_the_tag_comes_from_codebuild_when_not_given(self):
        r = self.run_script(CODEBUILD_WEBHOOK_TRIGGER=f"tag/{TAG}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"release create {TAG}", self.log.read_text())
        self.assertNotEqual(self.run_script(CODEBUILD_WEBHOOK_TRIGGER="branch/main").returncode, 0)

    def test_every_misconfiguration_stops_before_the_build(self):
        cases = [
            ("no tag", dict(), ()),
            ("wrong tag", dict(RELEASE_TAG="v0.0.1"), ()),
            ("no kms key", dict(RELEASE_TAG=TAG), ("COSIGN_KMS_KEY",)),
            ("key file instead of kms", dict(RELEASE_TAG=TAG, COSIGN_KMS_KEY="/keys/cosign.key"), ()),
            ("empty kms ref", dict(RELEASE_TAG=TAG, COSIGN_KMS_KEY="awskms:///"), ()),
            ("other scheme", dict(RELEASE_TAG=TAG, COSIGN_KMS_KEY="hashivault://x"), ()),
            ("no token", dict(RELEASE_TAG=TAG), ("GH_TOKEN",)),
            ("no public key", dict(RELEASE_TAG=TAG, RELEASE_PUBKEY=str(self.out / "absent.pub")), ()),
        ]
        for name, env, drop in cases:
            with self.subTest(name):
                self.log.write_text("")
                r = self.run_script(drop=drop, **env)
                self.assertNotEqual(r.returncode, 0, name)
                self.assertEqual(self.calls(), [], f"{name}: something ran before the checks")
        # no tag at all is exit 2 (usage), as documented
        self.assertEqual(self.run_script().returncode, 2)

    def test_a_signature_that_does_not_verify_with_the_clients_key_never_publishes(self):
        r = self.run_script("--tag", TAG, FAKE_COSIGN_KEYTEXT="-----BEGIN PUBLIC KEY-----\nWRONG-KMS-KEY\n-----END PUBLIC KEY-----\n")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls(), ["uv", "sign-blob", "verify-blob"])      # gh never ran

    def test_a_failed_build_publishes_nothing(self):
        (self.bin / "uv").write_text("#!/bin/sh\necho uv >> \"$FAKE_LOG\"\nexit 3\n")
        r = self.run_script("--tag", TAG)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls(), ["uv"])

    def test_two_wheels_or_none_stop_the_release(self):
        (self.bin / "uv").write_text("#!/bin/sh\necho uv >> \"$FAKE_LOG\"\n")           # builds nothing
        self.assertNotEqual(self.run_script("--tag", TAG).returncode, 0)
        self.assertEqual(self.calls(), ["uv"])

    def test_a_signature_cosign_did_not_write_stops_the_release(self):
        (self.bin / "cosign").write_text("#!/bin/sh\necho \"$1\" >> \"$FAKE_LOG\"\n")    # exits 0 but writes no signature
        r = self.run_script("--tag", TAG)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.calls(), ["uv", "sign-blob"])


class ReleaseBuildspec(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "ci" / "release.buildspec.yml").read_text()
        self.code = "\n".join(ln for ln in self.text.splitlines() if not ln.lstrip().startswith("#"))

    def test_it_is_a_v_tag_build_that_runs_the_tests_then_the_release_script(self):
        self.assertTrue(self.text.startswith("# REL-PIPE-01"))
        self.assertIn("version: 0.2", self.code)
        self.assertIn('tag/v*) ;; *)', self.code)                                   # refuses anything but a v* tag
        self.assertLess(self.code.index("sh tools/ci-matrix.sh"), self.code.index("sh tools/release.sh"))
        self.assertNotIn("--dry-run", self.code)

    def test_no_secret_or_key_material_and_nothing_piped_to_a_shell(self):
        for pat in (r"AKIA[0-9A-Z]{16}", r"gh[pousr]_[A-Za-z0-9]{20,}", r"BEGIN [A-Z ]*PRIVATE KEY", r"\|\s*(ba)?sh\b", r"curl[^\n]*\|\s*(ba)?sh"):
            self.assertIsNone(re.search(pat, self.code), pat)
        self.assertIn("secrets-manager:", self.code)                                # the token is referenced by name only
        self.assertIsNone(re.search(r"^\s*COSIGN_KMS_KEY:", self.code, re.M))                              # the key reference is the project's setting, not a literal here

    def test_downloaded_tools_are_checksummed_before_install(self):
        for tool, var in (("cosign", "COSIGN_SHA256"), ("gh", "GH_SHA256")):
            i = self.code.index(f"{var}}}")
            self.assertIn("sha256sum -c -", self.code[i:i + 120], tool)
            self.assertLess(self.code.index("sha256sum -c -", i), self.code.index(f"install -m 0755", i))
        self.assertIn("--proto '=https'", self.code)

    def test_the_script_is_posix_sh_and_syntax_checks(self):
        r = subprocess.run(["sh", "-n", str(ROOT / "tools" / "release.sh")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        # The buildspec runs it through `sh`, so the file mode is irrelevant. ci-matrix copies the tree and drops the
        # executable bit, so os.access(X_OK) was true locally and false in CI.
        buildspec = (ROOT / "ci" / "release.buildspec.yml").read_text()
        self.assertIn("sh tools/release.sh", buildspec)


if __name__ == "__main__":
    unittest.main()
