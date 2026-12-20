"""GRM-46 localkey store against the REAL macOS `security` CLI. Opt-in: skipped unless sys.platform == "darwin" AND OSS_KEYCHAIN_IT=1.
Skipped by default and in CI. Run: OSS_KEYCHAIN_IT=1 python3 -m unittest tests.test_localkey_keychain_it -v

What it touches: a THROWAWAY keychain file in a temp dir (created, unlocked, locked, deleted by this test), and nothing in the login keychain.
localkey has no keychain argument (it always uses the default search list), so the test points the module at the throwaway file from outside, without
changing oss/: it sets localkey.SERVICE to a unique `oss-it-<uuid>` and wraps localkey._security to append the throwaway keychain path to every
add/find/delete-generic-password call (and to the add line sent on stdin). The wrapper refuses to run any other `security` command. Cleanup removes the
keychain file and restores the user's keychain search list; afterwards the test checks that the unique service is absent from the login keychain too.
Secrets are never printed and never on argv (the key goes in on stdin through `security -i`)."""
import os, subprocess, sys, tempfile, unittest, uuid  # noqa: E401
from pathlib import Path
from unittest import mock

ENABLED = sys.platform == "darwin" and os.environ.get("OSS_KEYCHAIN_IT") == "1"
if ENABLED:
    from oss.sync import localkey
    from oss import paths  # noqa: F401


def sec(*args, stdin=None):
    r = subprocess.run(["security", *args], capture_output=True, text=True, timeout=60, input=stdin)
    return r.returncode, r.stdout, r.stderr


def keychain_list():
    return sec("list-keychains", "-d", "user")[1].split()


@unittest.skipUnless(ENABLED, "opt-in: needs macOS and OSS_KEYCHAIN_IT=1")
class RealKeychain(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="oss-kc-it-")
        cls.kc = str(Path(cls.tmp.name).resolve() / "oss-it.keychain-db")
        cls.pw = uuid.uuid4().hex
        cls.service = f"oss-it-{uuid.uuid4().hex}"
        cls.search_before = keychain_list()
        cls.addClassCleanup(cls._teardown)
        rc, _, _ = sec("create-keychain", "-p", cls.pw, cls.kc)
        if rc != 0:
            raise unittest.SkipTest("could not create a throwaway keychain here")
        cls.unlock()
        sec("set-keychain-settings", cls.kc)                      # no auto-lock timeout

    @classmethod
    def unlock(cls):
        assert sec("unlock-keychain", "-p", cls.pw, cls.kc)[0] == 0

    @classmethod
    def _teardown(cls):
        sec("delete-keychain", cls.kc)
        if keychain_list() != cls.search_before:                  # create-keychain may add the file to the user's search list: put it back
            sec("list-keychains", "-d", "user", "-s", *cls.search_before)
        cls.tmp.cleanup()

    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="oss-kc-home-")
        self.addCleanup(self.home.cleanup)
        env = mock.patch.dict(os.environ, {"OSS_HOME": self.home.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("OSS_LOCAL_KEY_BACKEND", None)
        self.calls = []
        real = localkey._security
        kc = self.kc

        def targeted(args, stdin=None):
            if args and args[0] in ("add-generic-password", "find-generic-password", "delete-generic-password"):
                args = [*args, kc]
            elif args == ["-i"] and stdin is not None and stdin.startswith("add-generic-password "):
                stdin = stdin.rstrip("\n") + f' "{kc}"\n'
            else:
                raise AssertionError("the test refuses to run an untargeted `security` command")
            self.calls.append(stdin.split()[0] if args == ["-i"] else args[0])
            return real(args, stdin=stdin)
        for p in (mock.patch.object(localkey, "SERVICE", self.service), mock.patch.object(localkey, "_security", targeted)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.delete_item)

    def account(self):
        return localkey._account()

    def delete_item(self):
        sec("delete-generic-password", "-s", self.service, "-a", self.account(), self.kc)

    def find(self, keychain=None):
        args = ["find-generic-password", "-s", self.service, "-a", self.account()]
        return sec(*args, *([keychain] if keychain else []))[0]

    def test_not_found_is_exit_44_and_means_absent(self):
        rc, _, _ = sec("find-generic-password", "-s", self.service, "-a", self.account(), "-w", self.kc)
        self.assertEqual(rc, localkey.NOT_FOUND)
        self.assertEqual(localkey._from_keychain(), (None, None))
        self.assertIsNone(localkey.load())

    def test_create_through_security_i_and_read_back(self):
        k = localkey.get_or_create()
        self.assertIn("add-generic-password", self.calls)
        self.assertEqual(self.find(self.kc), 0)                   # the item is in the throwaway keychain
        self.assertFalse(Path(self.home.name, "keys", localkey.FILE_NAME).exists(), "the key fell back to the file")
        again = localkey.load()
        self.assertEqual((again.kid, bytes(again.key())), (k.kid, bytes(k.key())))
        self.assertEqual(localkey.get_or_create().kid, k.kid)     # a second call mints nothing new
        again.wipe()
        k.wipe()

    def test_no_secret_on_argv(self):
        seen = []
        orig = subprocess.run

        def spy(cmd, *a, **kw):
            seen.append(list(cmd))
            return orig(cmd, *a, **kw)
        with mock.patch.object(subprocess, "run", spy):
            k = localkey.get_or_create()
        value = f"{k.kid}:"
        self.assertTrue(seen)
        self.assertFalse(any(value in " ".join(c) for c in seen), "the key reached a command line")
        self.assertTrue(any(c[:2] == ["security", "-i"] for c in seen))
        k.wipe()

    # `security find-generic-password -w` on a LOCKED keychain waits for an unlock prompt and never exits; localkey must read that timeout as an
    # ERROR (SEC-LOCALKEY-LOCKED-01), never as absent. The wait is shortened to 5 s here; an unlock dialog may flash.
    def test_a_locked_keychain_is_an_error_never_absent(self):
        k = localkey.get_or_create()
        k.wipe()
        self.addCleanup(self.unlock)
        self.assertEqual(sec("lock-keychain", self.kc)[0], 0)
        orig = subprocess.run
        with mock.patch.object(localkey.subprocess, "run", lambda cmd, **kw: orig(cmd, **{**kw, "timeout": 5})):
            key, err = localkey._from_keychain()
            self.assertIsNone(key)
            self.assertIsNotNone(err, "a locked keychain was reported as absent")
            self.assertFalse(Path(self.home.name, "keys", localkey.FILE_NAME).exists())
            with self.assertRaises(localkey.LocalKeyError):
                localkey.get_or_create()
        self.assertFalse(Path(self.home.name, "keys", localkey.FILE_NAME).exists(), "a second key was minted while the keychain was locked")

    def test_a_keychain_key_and_a_file_key_together_is_an_error_in_the_real_keychain(self):
        k = localkey.get_or_create()
        k.wipe()
        key_file = Path(self.home.name, "keys", localkey.FILE_NAME)
        key_file.parent.mkdir(parents=True, exist_ok=True)
        import base64
        key_file.write_text("lk-fileone:" + base64.b64encode(os.urandom(32)).decode() + "\n")
        os.chmod(key_file, 0o600)
        before = key_file.read_text()
        for fn in (localkey.load, localkey.require, localkey.get_or_create):
            with self.assertRaises(localkey.LocalKeyError) as c:
                fn()
            self.assertIn("LOCAL-KEY-RECOVERY", str(c.exception))
        self.assertEqual(key_file.read_text(), before)
        self.assertEqual(self.find(self.kc), 0)                   # the Keychain item is untouched
        with mock.patch.dict(os.environ, {"OSS_LOCAL_KEY_BACKEND": "keychain"}):
            self.assertIsNotNone(localkey.load())

    def test_cleanup_deletes_only_the_unique_service_item(self):
        k = localkey.get_or_create()
        k.wipe()
        other = sec("add-generic-password", "-s", self.service + "-other", "-a", "x", "-w", "not-a-secret", self.kc)[0]
        self.assertEqual(other, 0)
        self.assertEqual(sec("delete-generic-password", "-s", self.service, "-a", self.account(), self.kc)[0], 0)
        self.assertEqual(self.find(self.kc), localkey.NOT_FOUND)
        self.assertEqual(sec("find-generic-password", "-s", self.service + "-other", "-a", "x", self.kc)[0], 0)
        sec("delete-generic-password", "-s", self.service + "-other", "-a", "x", self.kc)

    def test_the_unique_service_is_not_in_the_login_keychain(self):
        localkey.get_or_create().wipe()
        rc = sec("find-generic-password", "-s", self.service)[0]    # default search list, untargeted
        self.assertEqual(rc, localkey.NOT_FOUND)


if __name__ == "__main__":
    unittest.main()
