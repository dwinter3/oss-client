"""GRM-46 / GRM-47: capture and pull encrypt at rest under a local key by default (local-aesgcm-v1); --plaintext opts out loudly;
hydrate and push read both forms and fail closed on a missing or wrong key. The macOS `security` CLI is always mocked: these tests
never touch the real Keychain, and OSS_HOME is a temp dir."""
import base64, contextlib, errno, io, json, os, stat, subprocess, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli  # noqa: E402
from oss.sync import capture, crypto, envelope, hydrate, localkey, store  # noqa: E402
from test_store import FakeService, SCOPE, TENANT, T, claude_home, make_client_tree, tree  # noqa: E402


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def objs(root):
    return {p: json.loads(p.read_text()) for p in Path(root).rglob("*.json.enc")}


def key_material():
    k = localkey.load()
    try:
        return base64.b64encode(bytes(k.key())).decode(), bytes(k.key()).hex()
    finally:
        k.wipe()


class LocalKeyFile(T):
    def test_created_on_first_use_with_private_modes(self):
        self.assertIsNone(localkey.load())
        k = localkey.get_or_create()
        k.wipe()
        f = localkey.key_file()
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(f.parent.stat().st_mode), 0o700)
        self.assertEqual(f.parent, Path(os.environ["OSS_HOME"]) / "keys")

    def test_one_key_per_home_and_stable(self):
        a, b = localkey.get_or_create(), localkey.get_or_create()
        self.assertEqual((a.kid, bytes(a.key())), (b.kid, bytes(b.key())))

    def test_a_group_or_world_readable_key_file_is_refused(self):
        localkey.get_or_create().wipe()
        os.chmod(localkey.key_file(), 0o644)
        with self.assertRaisesRegex(localkey.LocalKeyError, "readable by other users"):
            localkey.load()

    def test_malformed_key_file_is_a_clear_error_without_its_contents(self):
        localkey.get_or_create().wipe()
        localkey.key_file().write_text("lk-1:not-base64!!SECRETISH\n")
        with self.assertRaises(localkey.LocalKeyError) as c:
            localkey.load()
        self.assertNotIn("SECRETISH", str(c.exception))

    def test_require_never_creates(self):
        with self.assertRaisesRegex(localkey.LocalKeyError, "no local at-rest key"):
            localkey.require()
        self.assertFalse(localkey.key_file().exists())

    def test_repr_never_shows_the_key(self):
        k = localkey.get_or_create()
        self.assertNotIn(base64.b64encode(bytes(k.key())).decode(), repr(k))
        k.wipe()
        with self.assertRaises(localkey.LocalKeyError):
            k.key()


class Keychain(T):
    """macOS path with `security` mocked."""

    def setUp(self):
        super().setUp()
        os.environ.pop("OSS_LOCAL_KEY_BACKEND", None)
        self.addCleanup(os.environ.__setitem__, "OSS_LOCAL_KEY_BACKEND", "file")
        self.store = {}
        self.calls = []
        self.fail_find = 0
        self.add_fails = False
        p = mock.patch.object(localkey, "_security", side_effect=self.fake)
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch.object(localkey.sys, "platform", "darwin")
        q.start()
        self.addCleanup(q.stop)

    def fake(self, args, stdin=None):
        import shlex
        self.calls.append((list(args), stdin))
        if self.fail_find and args[0] == "find-generic-password":
            return self.fail_find, ""
        if args == ["-i"]:
            a = shlex.split(stdin)
            if self.add_fails:
                return 0, ""                       # interactive mode can "succeed" without storing anything
            self.store[(a[a.index("-s") + 1], a[a.index("-a") + 1])] = a[a.index("-w") + 1]
            return 0, ""
        if args[0] == "find-generic-password":
            v = self.store.get((args[args.index("-s") + 1], args[args.index("-a") + 1]))
            return (0, v + "\n") if v else (44, "")
        return 1, ""

    def test_key_is_created_in_the_keychain_not_on_disk(self):
        k = localkey.get_or_create()
        k.wipe()
        self.assertIn(("oss-local-at-rest", str(Path(os.environ["OSS_HOME"]))), self.store)
        self.assertFalse(localkey.key_file().exists())
        again = localkey.load()
        self.assertEqual(again.kid, k.kid)
        again.wipe()

    def test_a_failed_keychain_write_falls_back_to_the_private_file(self):
        self.add_fails = True
        localkey.get_or_create().wipe()
        self.assertEqual(stat.S_IMODE(localkey.key_file().stat().st_mode), 0o600)

    def test_the_key_is_never_on_argv_and_never_overwrites(self):
        localkey.get_or_create().wipe()
        (value,) = self.store.values()
        for args, stdin in self.calls:
            self.assertNotIn(value, " ".join(args))
            self.assertNotIn("-U", args)
            self.assertNotIn("-U", (stdin or "").split())
        self.assertTrue(any(args == ["-i"] and value in stdin for args, stdin in self.calls))

    def test_an_unreadable_keychain_is_not_absent_and_never_leads_to_a_second_key(self):
        k = localkey.get_or_create()
        before = (k.kid, dict(self.store))
        k.wipe()
        self.fail_find = 36                         # e.g. locked / denied: anything but "not found"
        for fn in (localkey.get_or_create, localkey.load, localkey.require):
            with self.assertRaisesRegex(localkey.LocalKeyError, "Keychain could not be read"):
                fn()
        self.assertEqual((before[0], before[1]), (before[0], self.store))     # nothing overwritten
        self.assertFalse(localkey.key_file().exists())                         # and no file key minted

    # SEC-LOCALKEY-LOCKED-01b: a Keychain key AND a key file (the locked-Keychain bug could leave both) is an error, never a silent choice.
    def both(self, same=False):
        kc = localkey.get_or_create()
        kc_kid, kc_raw = kc.kid, bytes(kc.key())
        kc.wipe()
        localkey.key_file().parent.mkdir(parents=True, exist_ok=True)
        raw = kc_raw if same else os.urandom(32)
        localkey.key_file().write_text("lk-fileone:" + base64.b64encode(raw).decode() + "\n")
        os.chmod(localkey.key_file(), 0o600)
        self.calls.clear()
        return kc_kid, kc_raw, raw

    def snapshot(self):
        return dict(self.store), localkey.key_file().read_text(), stat.S_IMODE(localkey.key_file().stat().st_mode)

    def test_both_backends_hold_keys_is_an_error_on_load_require_and_get_or_create(self):
        for same in (False, True):
            with self.subTest(same=same):
                self.store.clear()
                if localkey.key_file().exists():
                    localkey.key_file().unlink()
                kc_kid, kc_raw, file_raw = self.both(same)
                before = self.snapshot()
                for fn in (localkey.load, localkey.require, localkey.get_or_create, lambda: localkey.require("lk-fileone"), lambda: localkey.load(kc_kid)):
                    with self.assertRaises(localkey.LocalKeyError) as c:
                        fn()
                    msg = str(c.exception)
                    self.assertIn("macOS Keychain", msg)
                    self.assertIn(str(localkey.key_file()), msg)
                    self.assertIn("docs/LOCAL-KEY-RECOVERY.md", msg)
                    self.assertIn("OSS_LOCAL_KEY_BACKEND", msg)
                    self.assertIn("byte-identical" if same else "different keys", msg)
                    for secret in (base64.b64encode(kc_raw).decode(), base64.b64encode(file_raw).decode()):
                        self.assertNotIn(secret, msg)
                self.assertEqual(self.snapshot(), before)                                   # nothing written, rewritten or deleted
                self.assertTrue(all(a[0] == "find-generic-password" for a, _ in self.calls), self.calls)   # no add, no delete

    def test_an_explicit_backend_choice_uses_only_that_backend(self):
        kc_kid, kc_raw, file_raw = self.both()
        before = self.snapshot()
        os.environ["OSS_LOCAL_KEY_BACKEND"] = "keychain"
        k = localkey.get_or_create()
        self.assertEqual((k.kid, bytes(k.key())), (kc_kid, kc_raw))
        k.wipe()
        with self.assertRaises(localkey.LocalKeyError):
            localkey.require("lk-fileone")                                                  # the file key is not seen under keychain
        os.environ["OSS_LOCAL_KEY_BACKEND"] = "file"
        self.calls.clear()
        k = localkey.get_or_create()
        self.assertEqual((k.kid, bytes(k.key())), ("lk-fileone", file_raw))
        k.wipe()
        self.assertEqual(self.calls, [])                                                    # the Keychain is not touched under file
        for backend in ("KEYCHAIN", " file "):
            os.environ["OSS_LOCAL_KEY_BACKEND"] = backend
            localkey.require().wipe()
        self.assertEqual(self.snapshot(), before)

    def test_a_single_backend_behaves_as_before(self):
        k = localkey.get_or_create()
        kid = k.kid
        k.wipe()
        self.assertEqual(localkey.load().kid, kid)
        self.assertEqual(localkey.require(kid).kid, kid)
        self.assertFalse(localkey.key_file().exists())
        self.store.clear()
        os.environ["OSS_LOCAL_KEY_BACKEND"] = "file"
        f = localkey.get_or_create()
        os.environ.pop("OSS_LOCAL_KEY_BACKEND")
        self.assertEqual(localkey.load().kid, f.kid)                                        # a file key alone, no Keychain item

    def test_keychain_backend_never_falls_back_to_a_file(self):
        os.environ["OSS_LOCAL_KEY_BACKEND"] = "keychain"
        self.add_fails = True
        with self.assertRaisesRegex(localkey.LocalKeyError, "BACKEND=keychain"):
            localkey.get_or_create()
        self.assertFalse(localkey.key_file().exists())
        with mock.patch.object(localkey.sys, "platform", "linux"):
            with self.assertRaisesRegex(localkey.LocalKeyError, "not available"):
                localkey.load()

    def test_file_backend_env_skips_the_keychain(self):
        os.environ["OSS_LOCAL_KEY_BACKEND"] = "file"
        localkey.get_or_create().wipe()
        self.assertEqual(self.calls, [])

    def test_missing_security_binary_falls_back(self):
        self.assertEqual(localkey.subprocess.run.__module__, "subprocess")
        with mock.patch.object(localkey, "_security", wraps=None) as m:
            m.return_value = (127, "")
            localkey.get_or_create().wipe()
        self.assertTrue(localkey.key_file().exists())

    def test_the_security_wrapper_turns_a_missing_binary_into_a_failure_code(self):
        mock.patch.stopall()                      # the real wrapper, with subprocess itself mocked
        with mock.patch.object(localkey.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(localkey._security(["find-generic-password"]), (127, ""))


    # SEC-LOCALKEY-LOCKED-01: a timeout (a locked Keychain waits for an unlock prompt) is an error, never "absent".
    def no_file_key(self):
        self.assertFalse(localkey.key_file().exists(), "a second key was minted")

    def test_the_wrapper_maps_each_failure_to_its_own_code(self):
        mock.patch.stopall()
        for exc, want in ((FileNotFoundError(), 127), (OSError(errno.ENOENT, "x"), 127), (PermissionError(errno.EACCES, "x"), 126),
                          (subprocess.TimeoutExpired("security", 30), 124), (subprocess.SubprocessError("x"), 126)):
            with self.subTest(exc=repr(exc)), mock.patch.object(localkey.subprocess, "run", side_effect=exc):
                self.assertEqual(localkey._security(["find-generic-password"]), (want, ""))

    def test_a_timeout_on_find_is_an_error_and_nothing_is_minted(self):
        for code in (localkey.TIMEOUT, localkey.UNRUNNABLE, 36, 1):
            with self.subTest(code=code):
                self.fail_find = code
                key, err = localkey._from_keychain()
                self.assertIsNone(key)
                self.assertIn("could not be read", err)
                for fn in (localkey.load, localkey.get_or_create, localkey.require):
                    with self.assertRaises(localkey.LocalKeyError):
                        fn()
                self.no_file_key()
                self.assertEqual(self.store, {})

    def test_no_binary_and_not_found_are_still_absent(self):
        for code in (localkey.NO_BINARY, localkey.NOT_FOUND):
            self.fail_find = code
            self.assertEqual(localkey._from_keychain(), (None, None))
        self.fail_find = 0
        self.assertEqual(localkey._from_keychain(), (None, None))             # nothing stored: 44 from the fake

    def test_a_timeout_on_the_add_does_not_fall_back_to_a_file_key(self):
        real = self.fake

        def slow_add(args, stdin=None):
            if args == ["-i"]:
                return localkey.TIMEOUT, ""
            return real(args, stdin)
        with mock.patch.object(localkey, "_security", side_effect=slow_add):
            with self.assertRaises(localkey.LocalKeyError):
                localkey.get_or_create()
        self.no_file_key()

    def test_a_timeout_on_the_read_back_does_not_fall_back_to_a_file_key(self):
        real = self.fake
        n = []

        def hang_after_add(args, stdin=None):
            if args == ["-i"]:
                n.append(1)
            if n and args[0] == "find-generic-password":
                return localkey.TIMEOUT, ""
            return real(args, stdin)
        with mock.patch.object(localkey, "_security", side_effect=hang_after_add):
            with self.assertRaises(localkey.LocalKeyError):
                localkey.get_or_create()
        self.no_file_key()

    def test_a_failed_write_that_reports_cleanly_still_falls_back(self):
        self.add_fails = True
        localkey.get_or_create().wipe()
        self.assertTrue(localkey.key_file().exists())


class PlaintextLeftover(T):
    def setUp(self):
        super().setUp()
        self.home, self.ws = claude_home(self.root)

    def test_capture_and_pull_say_when_old_plaintext_objects_remain(self):
        out = self.root / "cap"
        capture.capture("claude", out, user_home=self.home, full=True, workspace=self.ws, alg="none")
        n = len(objs(out))
        rc, o, err = run("capture", "--harness", "claude", "--out", str(out), "--workspace", str(self.ws), "--user-home", str(self.home), "--full")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"NOTE: {n} existing object(s) in {out} are still PLAINTEXT", o)
        self.assertIn("encryption: local-aesgcm-v1", o)
        self.assertEqual(json.loads((out / "summary.json").read_text())["existing_plaintext_objects"], n)
        self.assertEqual({e["alg"] for e in objs(out).values()}, {"none"})      # not silently rewritten
        _, o2, _ = run("capture", "--harness", "claude", "--out", str(self.root / "fresh"), "--workspace", str(self.ws), "--user-home", str(self.home), "--full")
        self.assertNotIn("NOTE", o2)

    def test_pull_says_so_too(self):
        svc = FakeService()
        cap = self.root / "c"
        capture.capture("claude", cap, user_home=self.home, full=True, workspace=self.ws, alg="none")
        store.push(svc, SCOPE, cap, TENANT)
        out = self.root / "p"
        store.pull(svc, SCOPE, out, TENANT, plaintext=True)
        with mock.patch.object(cli, "store_client", return_value=(svc, TENANT)):
            rc, o, _ = run("pull", "--scope", SCOPE, "--out", str(out))
        self.assertEqual(rc, 0)
        self.assertIn("still PLAINTEXT (alg none) and were not rewritten", o)


class Envelope(T):
    def rec(self, i="a" * 32):
        return {"id": i, "type": "memory.fact", "harness": "claude", "created_at": "2026-01-02T03:04:05Z", "payload": {"text": "SECRET-MARKER"}}

    def setUp(self):
        super().setUp()
        self.lk = localkey.get_or_create()
        self.addCleanup(self.lk.wipe)

    def test_round_trip_and_ciphertext_hides_the_record(self):
        env = envelope.seal(self.rec(), crypto.LOCAL_ALG, scope="personal", lk=self.lk)
        self.assertEqual((env["alg"], env["kid"]), ("local-aesgcm-v1", self.lk.kid))
        self.assertNotIn("SECRET-MARKER", json.dumps(env))
        self.assertNotIn("record", env)
        self.assertEqual(envelope.open_envelope(env), self.rec())

    def test_aad_path_matches_the_store_key_layout(self):
        env = envelope.seal(self.rec(), crypto.LOCAL_ALG, scope="personal", lk=self.lk)
        self.assertEqual(crypto.local_path(env), envelope.object_key(env))
        env2 = {**env, "created_at": None}
        self.assertEqual(crypto.local_path(env2), envelope.object_key(env2))

    def test_fresh_nonce_per_object(self):
        a = envelope.seal(self.rec(), crypto.LOCAL_ALG, lk=self.lk)
        b = envelope.seal(self.rec(), crypto.LOCAL_ALG, lk=self.lk)
        self.assertNotEqual((a["nonce"], a["ct"]), (b["nonce"], b["ct"]))

    def test_wrong_key(self):
        env = envelope.seal(self.rec(), crypto.LOCAL_ALG, lk=self.lk)
        other = localkey.LocalKey("lk-other", os.urandom(32))
        with self.assertRaises(envelope.LocalKeyProblem):
            envelope.open_envelope(env, local_key=lambda kid: other)

    def test_missing_key(self):
        env = envelope.seal(self.rec(), crypto.LOCAL_ALG, lk=self.lk)
        localkey.key_file().unlink()
        with self.assertRaisesRegex(envelope.LocalKeyProblem, "no local at-rest key"):
            envelope.open_envelope(env)

    def test_tampered_ciphertext_fails_the_gcm_tag(self):
        env = envelope.seal(self.rec(), crypto.LOCAL_ALG, lk=self.lk)
        ct = bytearray(base64.b64decode(env["ct"]))
        ct[0] ^= 1
        env["ct"] = base64.b64encode(bytes(ct)).decode()
        with self.assertRaisesRegex(envelope.LocalKeyProblem, "altered or moved"):
            envelope.open_envelope(env)

    def test_aad_binds_every_routing_field_and_the_path(self):
        env = envelope.seal(self.rec(), crypto.LOCAL_ALG, scope="personal", lk=self.lk)
        for field, new in (("id", "b" * 32), ("type", "convention"), ("harness", "codex"), ("scope", "team"),
                           ("created_at", "2027-01-01T00:00:00Z"), ("kid", "lk-other")):
            with self.subTest(field=field):
                with self.assertRaises(envelope.LocalKeyProblem):
                    envelope.open_envelope({**env, field: new})

    def test_rejects_extra_or_missing_fields_and_unknown_versions(self):
        env = envelope.seal(self.rec(), crypto.LOCAL_ALG, lk=self.lk)
        with self.assertRaises(envelope.LocalKeyProblem):
            envelope.open_envelope({**env, "record": {}})
        with self.assertRaises(envelope.EnvelopeError):
            envelope.open_envelope({**env, "v": 2})

    def test_seal_without_a_key_is_an_error_not_plaintext(self):
        with self.assertRaises(envelope.EnvelopeError):
            envelope.seal(self.rec(), crypto.LOCAL_ALG)


class CaptureCli(T):
    def setUp(self):
        super().setUp()
        self.home, self.ws = claude_home(self.root)

    def cap(self, *extra, out="cap"):
        return run("capture", "--harness", "claude", "--out", str(self.root / out), "--workspace", str(self.ws),
                   "--user-home", str(self.home), "--full", *extra)

    def test_default_encrypts_and_says_so(self):
        rc, out, err = self.cap()
        self.assertEqual(rc, 0, err)
        self.assertIn("encryption: local-aesgcm-v1 (AES-256-GCM under this machine's local key", out)
        self.assertNotIn("WARNING", err)
        envs = objs(self.root / "cap")
        self.assertTrue(envs)
        self.assertEqual({e["alg"] for e in envs.values()}, {"local-aesgcm-v1"})
        self.assertNotIn("record", next(iter(envs.values())))
        blob = "".join(p.read_text() for p in envs)
        for needle in ("Uses tabs", "Never force push", "Please fix the parser"):
            self.assertNotIn(needle, blob)
        self.assertEqual(json.loads((self.root / "cap" / "summary.json").read_text())["alg"], "local-aesgcm-v1")

    def test_plaintext_flag_warns_loudly_and_writes_alg_none(self):
        rc, out, err = self.cap("--plaintext")
        self.assertEqual(rc, 0, err)
        self.assertIn("WARNING --plaintext: objects are written UNENCRYPTED (alg none)", err)
        self.assertIn("encryption: NONE (plaintext, --plaintext)", out)
        self.assertEqual({e["alg"] for e in objs(self.root / "cap").values()}, {"none"})
        self.assertFalse(localkey.key_file().exists())     # plaintext never creates a key

    def test_plaintext_with_an_explicit_alg_is_refused(self):
        rc, _, err = self.cap("--plaintext", "--alg", "local-aesgcm-v1")
        self.assertNotEqual(rc, 0)
        self.assertIn("--plaintext cannot be combined with --alg", str(rc) + err)

    def test_rerun_does_not_rewrite_immutable_objects(self):
        self.cap()
        before = {p: p.read_text() for p in objs(self.root / "cap")}
        rc, out, _ = self.cap()
        self.assertEqual(rc, 0)
        self.assertEqual(before, {p: p.read_text() for p in objs(self.root / "cap")})

    def test_the_key_never_appears_in_output_logs_or_objects(self):
        rc, out, err = self.cap()
        b64, hexk = key_material()
        ws = self.root / "w"
        ws.mkdir()
        rc2, out2, err2 = run("hydrate", "--harness", "codex", "--in", str(self.root / "cap"), "--workspace", str(ws))
        self.assertEqual(rc2, 0, err2)
        blob = out + err + out2 + err2
        keypath = str(localkey.key_file())
        for secret in (b64, hexk, b64.rstrip("=")):
            self.assertNotIn(secret, blob)
        self.assertNotIn(keypath, blob)
        for p in list(Path(self.root / "cap").rglob("*")) + list(ws.rglob("*")):
            if p.is_file():
                self.assertNotIn(b64, p.read_text(errors="ignore"), p)


class HydrateReads(T):
    def setUp(self):
        super().setUp()
        self.home, self.ws = claude_home(self.root)
        self.cap = self.root / "cap"
        capture.capture("claude", self.cap, user_home=self.home, full=True, workspace=self.ws, alg=crypto.LOCAL_ALG)
        self.target = self.root / "w"
        self.target.mkdir()

    def hy(self):
        return run("hydrate", "--harness", "codex", "--in", str(self.cap), "--workspace", str(self.target))

    def test_hydrate_reads_local_objects(self):
        rc, out, err = self.hy()
        self.assertEqual(rc, 0, err)
        self.assertIn("record(s) used", out)
        self.assertIn("Imported from other harnesses", (self.target / "AGENTS.md").read_text())

    def test_mixed_none_and_local_objects(self):
        plain = self.root / "plain"
        capture.capture("claude", plain, user_home=self.home, full=True, workspace=self.ws, alg="none")
        both = hydrate.load_records(self.cap) + hydrate.load_records(plain)
        self.assertEqual(len(both) % 2, 0)
        # drop a plaintext copy of every second object into the encrypted tree: one directory, both algs
        n = 0
        for p, e in objs(plain).items():
            dest = self.cap / p.relative_to(plain)
            if not dest.exists():
                continue
            if n % 2 == 0:
                dest.write_text(p.read_text())
            n += 1
        algs = {e["alg"] for e in objs(self.cap).values()}
        self.assertEqual(algs, {"none", "local-aesgcm-v1"})
        recs = hydrate.load_records(self.cap)
        self.assertEqual(sorted(r["id"] for r in recs), sorted(r["id"] for r in hydrate.load_records(plain)))
        self.assertEqual(self.hy()[0], 0)

    def test_missing_key_is_a_clear_nonzero_exit_and_writes_nothing(self):
        localkey.key_file().unlink()
        rc, out, err = self.hy()
        self.assertEqual(rc, 1)
        self.assertIn("no local at-rest key", err)
        self.assertIn("Nothing was written", err)
        self.assertFalse((self.target / "AGENTS.md").exists())
        self.assertEqual(out, "")

    def test_wrong_key_is_a_clear_nonzero_exit_and_writes_nothing(self):
        f = localkey.key_file()
        f.write_text("lk-wrong:" + base64.b64encode(os.urandom(32)).decode() + "\n")
        rc, out, err = self.hy()
        self.assertEqual(rc, 1)
        self.assertIn("were encrypted with key", err)
        self.assertIn("lk-wrong", err)
        self.assertFalse((self.target / "AGENTS.md").exists())

    def test_same_key_id_but_different_key_bytes_fails_the_tag_check(self):
        kid = localkey.load().kid
        localkey.key_file().write_text(f"{kid}:" + base64.b64encode(os.urandom(32)).decode() + "\n")
        rc, _, err = self.hy()
        self.assertEqual(rc, 1)
        self.assertIn("wrong local key, or the object was altered or moved", err)
        self.assertFalse((self.target / "AGENTS.md").exists())

    def test_one_tampered_object_stops_the_whole_run(self):
        p = next(q for q, e in objs(self.cap).items() if e["type"] == "memory.fact")
        e = json.loads(p.read_text())
        ct = bytearray(base64.b64decode(e["ct"]))
        ct[-1] ^= 1
        e["ct"] = base64.b64encode(bytes(ct)).decode()
        p.write_text(json.dumps(e))
        rc, _, err = self.hy()
        self.assertEqual(rc, 1)
        self.assertFalse((self.target / "AGENTS.md").exists())

    def test_an_object_moved_to_another_path_is_rejected(self):
        facts = sorted(q for q, e in objs(self.cap).items() if e["type"] == "memory.fact")
        self.assertGreaterEqual(len(facts), 1)
        src = facts[0]
        dest = src.parent / ("c" * 32 + ".json.enc")          # same directory, a different id's filename
        dest.write_text(src.read_text())
        rc, _, err = self.hy()
        self.assertEqual(rc, 1)
        self.assertIn("not at the path it was encrypted for", err)
        self.assertFalse((self.target / "AGENTS.md").exists())


class PushPull(T):
    def setUp(self):
        super().setUp()
        self.home, self.ws = claude_home(self.root)
        self.cap = self.root / "cap"
        capture.capture("claude", self.cap, user_home=self.home, full=True, workspace=self.ws, alg=crypto.LOCAL_ALG)
        self.svc = FakeService()

    def test_push_opens_local_objects_and_uploads_only_service_ciphertext(self):
        r = store.push(self.svc, SCOPE, self.cap, TENANT)
        total = len(tree(self.cap))
        self.assertEqual((r["pushed"], r["failed"], r["refused_plaintext"]), (total, [], 0))
        for raw in self.svc.objects.values():
            self.assertEqual(json.loads(raw)["alg"], crypto.ALG)
            self.assertNotIn(b"local-aesgcm-v1", raw)

    def test_push_without_the_key_fails_closed(self):
        localkey.key_file().unlink()
        r = store.push(self.svc, SCOPE, self.cap, TENANT)
        self.assertEqual(r["pushed"], 0)
        self.assertTrue(r["failed"])
        self.assertIn("no local at-rest key", r["failed"][0])
        self.assertEqual(self.svc.objects, {})

    def test_push_with_the_wrong_key_fails_closed(self):
        localkey.key_file().write_text("lk-wrong:" + base64.b64encode(os.urandom(32)).decode() + "\n")
        r = store.push(self.svc, SCOPE, self.cap, TENANT)
        self.assertEqual((r["pushed"], self.svc.objects), (0, {}))
        self.assertTrue(r["failed"])

    def test_push_handles_a_mix_of_none_and_local(self):
        n = 0
        for p, e in objs(self.cap).items():
            if n % 2 == 0:
                e2 = envelope.seal(envelope.open_envelope(e), "none", scope="personal")
                p.write_text(json.dumps(e2))
            n += 1
        r = store.push(self.svc, SCOPE, self.cap, TENANT)
        self.assertEqual((r["failed"], r["pushed"]), ([], len(tree(self.cap))))

    def test_pull_encrypts_locally_by_default_and_round_trips(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        out = self.root / "pulled"
        p = store.pull(self.svc, SCOPE, out, TENANT)
        self.assertEqual((p["written"], p["failed"], p["alg"]), (len(tree(self.cap)), [], "local-aesgcm-v1"))
        got = objs(out)
        self.assertEqual({e["alg"] for e in got.values()}, {"local-aesgcm-v1"})
        self.assertNotIn("Never force push", "".join(q.read_text() for q in got))
        want = sorted(r["id"] for r in hydrate.load_records(self.cap))
        self.assertEqual(sorted(r["id"] for r in hydrate.load_records(out)), want)

    def test_pull_plaintext_opt_out_writes_alg_none(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        out = self.root / "pulled"
        p = store.pull(self.svc, SCOPE, out, TENANT, plaintext=True)
        self.assertEqual(p["alg"], "none")
        self.assertEqual({e["alg"] for e in objs(out).values()}, {"none"})

    def test_pull_fails_before_downloading_if_the_key_cannot_be_made(self):
        with mock.patch.object(localkey, "get_or_create", side_effect=localkey.LocalKeyError("nope")):
            with self.assertRaisesRegex(ValueError, "cannot get the local at-rest key"):
                store.pull(self.svc, SCOPE, self.root / "o", TENANT)
        self.assertFalse((self.root / "o").exists())

    def pull_cli(self, *extra):
        with mock.patch.object(cli, "store_client", return_value=(self.svc, TENANT)):
            return run("pull", "--scope", SCOPE, "--out", str(self.root / "cli-out"), *extra)

    def test_pull_cli_output_names_location_and_encryption(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        rc, out, err = self.pull_cli()
        self.assertEqual(rc, 0, err)
        self.assertIn(f"written to {self.root / 'cli-out'} on this machine, encrypted at rest with the local key (local-aesgcm-v1)", out)
        self.assertIn("written (encrypted, local-aesgcm-v1)", out)
        self.assertNotIn("WARNING", err)

    def test_pull_cli_plaintext_warns(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        rc, out, err = self.pull_cli("--plaintext")
        self.assertEqual(rc, 0, err)
        self.assertIn("WARNING --plaintext: objects are written UNENCRYPTED (alg none)", err)
        self.assertIn("written (PLAINTEXT, alg none)", out)

    def test_pull_help_states_where_and_how_it_is_encrypted(self):
        _, out, _ = run("pull", "--help")
        flat = " ".join(out.split())
        self.assertIn("encrypted at rest with the local key", flat)
        self.assertIn("--plaintext", flat)
        self.assertIn("directory on THIS machine", flat)


class Help(T):
    def test_capture_help_documents_plaintext(self):
        _, out, _ = run("capture", "--help")
        flat = " ".join(out.split())
        self.assertIn("--plaintext write UNENCRYPTED objects (alg none)", flat)


if __name__ == "__main__":
    unittest.main()
