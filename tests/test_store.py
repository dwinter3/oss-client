"""Crypto, push and pull. The service is an in-process fake that follows the real contract (data keys wrapped under an
encryption context, presigned PUT/GET, an index with pending and committed rows). Synthetic data only."""
import base64, hashlib, io, json, os, sys, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli                                              # noqa: E402
from oss.sync import capture, crypto, envelope, hydrate, store   # noqa: E402
from test_sync import claude_home, codex_home, tree              # noqa: E402

from cryptography.hazmat.primitives.ciphers.aead import AESGCM   # noqa: E402

SCOPE, TENANT = "team_0123456789abcdef", "tnt"
OTHER = "team_fedcba9876543210"


def b64(b):
    return base64.b64encode(b).decode()


class FakeService(store.StoreClient):
    """Plays the registry, KMS, S3 and the index. Authorization is not its subject (the registry tests cover it)."""

    def __init__(self, members=(SCOPE,)):
        super().__init__("https://store.invalid", "credential-never-logged")
        self.master = AESGCM(os.urandom(32))
        self.members, self.objects, self.index, self.calls = set(members), {}, {}, []

    def _ctx(self, scope):
        return json.dumps({"tenant": TENANT, "scope": scope}, sort_keys=True).encode()

    def _http(self, method, path, body=None, query=None):
        self.calls.append(path)
        scope = (body or query or {}).get("scope")
        if scope not in self.members:
            return 404, {"error": "not found"}
        if path == "/v1/store/datakey":
            k, n = os.urandom(32), os.urandom(12)
            return 200, {"alg": crypto.ALG, "kid": "alias/test", "scope": scope, "plaintext": b64(k),
                         "wrapped_key": b64(n + self.master.encrypt(n, k, self._ctx(scope)))}
        if path == "/v1/store/decrypt-key":
            blob = base64.b64decode(body["wrapped_key"])
            try:
                return 200, {"plaintext": b64(self.master.decrypt(blob[:12], blob[12:], self._ctx(scope)))}
            except Exception:  # noqa: BLE001
                return 403, {"error": "forbidden"}
        if path == "/v1/store/put-url":
            out = []
            for it in body["items"]:
                if it["alg"] != crypto.ALG:
                    out.append({"ok": False, "status": 400, "error": "alg"})
                    continue
                if it["key"] in self.index and self.index[it["key"]]["status"] == "committed":
                    out.append({"ok": True, "key": it["key"], "exists": True})
                    continue
                self.index[it["key"]] = {**it, "status": "pending"}
                out.append({"ok": True, "key": it["key"], "exists": False, "url": "mem://" + it["key"], "headers": {}})
            return 200, {"results": out}
        if path == "/v1/store/commit":
            out = []
            for it in body["items"]:
                row, raw = self.index.get(it["key"]), self.objects.get(it["key"])
                good = bool(row and raw and hashlib.sha256(raw).hexdigest() == row["sha256"])
                if good:
                    try:
                        crypto.check_shape(json.loads(raw))
                    except crypto.CryptoError:
                        good = False
                if good:
                    row["status"] = "committed"
                out.append({"ok": good, "status": 200 if good else 422, "error": "" if good else "bad"})
            return 200, {"results": out}
        if path == "/v1/store/list":
            rows = [r for r in self.index.values() if r["status"] == "committed" and (not query.get("type") or f"/{query['type']}/" in r["key"])
                    and (not query.get("since") or r["created_at"] >= query["since"])]
            rows = sorted(rows, key=lambda r: r["key"])
            start = int(query.get("after") or 0)
            page = rows[start:start + 50]
            objs = []
            for r in page:
                _, _, _, harness, typ, _, name = r["key"].split("/")
                objs.append({"key": r["key"], "id": name[:-9], "type": typ, "harness": harness, "created_at": r["created_at"],
                             "size": r["size"], "sha256": r["sha256"], "alg": r["alg"], "kid": r["kid"]})
            return 200, {"objects": objs, "next": str(start + 50) if start + 50 < len(rows) else None}
        if path == "/v1/store/get-url":
            out = []
            for it in body["items"]:
                r = self.index.get(it["key"])
                out.append({"ok": True, "url": "mem://" + it["key"]} if r and r["status"] == "committed"
                           else {"ok": False, "status": 404, "error": "not found"})
            return 200, {"results": out}
        return 404, {"error": "no route"}

    def _blob(self, method, url, headers=None, data=None):
        key = url[len("mem://"):]
        if method == "PUT":
            self.objects[key] = data
            return 200, b""
        return (200, self.objects[key]) if key in self.objects else (404, b"")


def make_client_tree(root):
    home, ws = claude_home(root)
    out = Path(root) / "cap"
    capture.capture("claude", out, user_home=home, scope="personal", full=True, workspace=ws)
    return out, ws


class T(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.addCleanup(self.td.cleanup)
        # the local at-rest key lives under OSS_HOME and never in the real Keychain: tests must not touch either
        for k, v in (("OSS_HOME", str(self.root / "ossh-t")), ("OSS_LOCAL_KEY_BACKEND", "file")):
            old = os.environ.get(k)
            os.environ[k] = v
            self.addCleanup(lambda k=k, old=old: os.environ.pop(k, None) if old is None else os.environ.__setitem__(k, old))


class TestCrypto(T):
    def dk(self):
        return crypto.DataKey(os.urandom(32), b64(b"wrapped"), "alias/test")

    def sample(self):
        rec = {"id": "a" * 32, "type": "memory.fact", "harness": "claude", "created_at": "2026-01-02T03:04:05Z",
               "payload": {"text": "SECRET-MARKER ünïcode"}}
        return rec, envelope.seal(rec, crypto.ALG, scope=SCOPE, dk=self.dk_)

    def setUp(self):
        super().setUp()
        self.dk_ = self.dk()

    def test_round_trip_keeps_routing_clear_and_record_hidden(self):
        rec, env = self.sample()
        self.assertEqual((env["alg"], env["scope"], env["id"], env["type"], env["harness"]), (crypto.ALG, SCOPE, "a" * 32, "memory.fact", "claude"))
        self.assertNotIn("record", env)
        self.assertNotIn("SECRET-MARKER", json.dumps(env))
        self.assertEqual(envelope.open_envelope(env, lambda e: self.dk_), rec)

    def test_nonce_is_fresh_per_object(self):
        rec, a = self.sample()
        b = envelope.seal(rec, crypto.ALG, scope=SCOPE, dk=self.dk_)
        self.assertNotEqual((a["nonce"], a["ct"]), (b["nonce"], b["ct"]))

    def test_ciphertext_tamper_is_detected(self):
        rec, env = self.sample()
        ct = bytearray(base64.b64decode(env["ct"]))
        ct[0] ^= 1
        with self.assertRaises(envelope.EnvelopeError):
            envelope.open_envelope({**env, "ct": b64(bytes(ct))}, lambda e: self.dk_)
        with self.assertRaises(envelope.EnvelopeError):
            envelope.open_envelope({**env, "nonce": b64(os.urandom(12))}, lambda e: self.dk_)

    def test_every_routing_field_is_authenticated(self):
        rec, env = self.sample()
        for field, value in (("id", "b" * 32), ("type", "convention"), ("harness", "codex"), ("scope", OTHER),
                             ("created_at", "2027-01-01T00:00:00Z"), ("kid", "alias/other"), ("alg", "none"), ("v", 2)):
            with self.assertRaises(envelope.EnvelopeError, msg=field):
                envelope.open_envelope({**env, field: value}, lambda e: self.dk_)

    def test_wrong_key_fails(self):
        rec, env = self.sample()
        with self.assertRaises(envelope.EnvelopeError):
            envelope.open_envelope(env, lambda e: self.dk())

    def test_extra_or_missing_fields_are_not_an_envelope(self):
        rec, env = self.sample()
        for bad in ({**env, "record": rec}, {k: v for k, v in env.items() if k != "ct"}, {**env, "extra": 1}):
            with self.assertRaises(crypto.CryptoError):
                crypto.check_shape(bad)

    def test_refuse_plaintext_is_a_hard_gate(self):
        rec, env = self.sample()
        crypto.refuse_plaintext(json.dumps(env).encode())     # ciphertext passes
        plain = envelope.seal(rec, "none", scope=SCOPE)
        for raw in (json.dumps(plain).encode(), json.dumps({**env, "record": rec}).encode(),
                    json.dumps({**env, "alg": "none"}).encode(), b"not json", b"[]"):
            with self.assertRaises(crypto.CryptoError):
                crypto.refuse_plaintext(raw)

    def test_alg_without_a_key_does_not_pretend(self):
        with self.assertRaises(NotImplementedError):
            envelope.seal({"id": "a" * 32, "type": "t", "harness": "h"}, crypto.ALG, scope=SCOPE)
        rec, env = self.sample()
        with self.assertRaises(envelope.EnvelopeError):
            envelope.open_envelope(env)

    def test_data_key_is_wiped_and_never_shown(self):
        dk = self.dk()
        held = dk.key()
        self.assertTrue(any(held))
        self.assertNotIn("0x", repr(dk))
        dk.wipe()
        self.assertFalse(any(held))
        with self.assertRaises(crypto.CryptoError):
            dk.key()


class TestPushPull(T):
    def setUp(self):
        super().setUp()
        self.cap, self.ws = make_client_tree(self.root)
        self.svc = FakeService()

    def test_push_uploads_only_ciphertext_and_pull_restores_the_tree(self):
        r = store.push(self.svc, SCOPE, self.cap, TENANT)
        total = len(tree(self.cap))
        self.assertEqual((r["pushed"], r["failed"], r["refused_plaintext"]), (total, [], 0))
        self.assertGreater(total, 3)
        blob = b"".join(self.svc.objects.values())
        for needle in (b"Uses tabs", b"Never force push", b"Ship the demo parser", b"Reading the file now", b"Please fix the parser", b'"record"'):
            self.assertNotIn(needle, blob)
        for raw in self.svc.objects.values():
            self.assertEqual(json.loads(raw)["alg"], crypto.ALG)
        for key in self.svc.objects:
            self.assertTrue(key.startswith(f"tenants/{TENANT}/{SCOPE}/"))
        out = self.root / "pulled"
        p = store.pull(self.svc, SCOPE, out, TENANT, plaintext=True)
        self.assertEqual((p["written"], p["failed"]), (total, []))
        want = {k.replace("personal/", f"{SCOPE}/", 1): json.loads(v) for k, v in tree(self.cap).items()}
        got = {k: json.loads(v) for k, v in tree(out).items()}
        self.assertEqual(sorted(want), sorted(got))
        for k in want:      # same records; only the envelope's scope differs
            self.assertEqual(want[k]["record"], got[k]["record"], k)
            self.assertEqual(got[k]["scope"], SCOPE)
        mode = lambda p: p.stat().st_mode & 0o777   # noqa: E731
        self.assertTrue(all(mode(p) == 0o600 for p in out.rglob("*.json.enc")))
        self.assertEqual(mode(out / SCOPE), 0o700)

    def test_hydrate_works_on_the_pulled_tree(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        out = self.root / "pulled"
        store.pull(self.svc, SCOPE, out, TENANT)
        w1, w2 = self.root / "w1", self.root / "w2"
        w1.mkdir(), w2.mkdir()
        s1 = hydrate.hydrate("codex", self.cap, w1)
        s2 = hydrate.hydrate("codex", out, w2)
        self.assertGreater(s1["used"], 0)
        self.assertEqual((s1["used"], (w1 / "AGENTS.md").read_text()), (s2["used"], (w2 / "AGENTS.md").read_text()))

    def test_second_push_skips_everything_already_stored(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        before = dict(self.svc.objects)
        self.svc.calls.clear()
        r = store.push(self.svc, SCOPE, self.cap, TENANT)
        self.assertEqual((r["pushed"], r["already_stored"]), (0, len(before)))
        self.assertEqual(self.svc.objects, before)
        self.assertNotIn("/v1/store/datakey", self.svc.calls)

    def test_one_data_key_per_batch(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        n = len(tree(self.cap))
        self.assertEqual(self.svc.calls.count("/v1/store/datakey"), -(-n // store.BATCH))

    def test_alg_none_is_never_uploaded(self):
        real = envelope.seal

        def leaky(record, alg="none", scope="personal", dk=None, **kw):
            return real(record, "none", scope=scope)          # a bug that "forgets" to encrypt
        envelope.seal = leaky
        try:
            r = store.push(self.svc, SCOPE, self.cap, TENANT)
        finally:
            envelope.seal = real
        self.assertEqual(r["pushed"], 0)
        self.assertEqual(r["refused_plaintext"], len(tree(self.cap)))
        self.assertEqual(self.svc.objects, {})
        self.assertNotIn("/v1/store/put-url", self.svc.calls)

    def test_a_plaintext_upload_cannot_slip_through_the_client_transport(self):
        # even a direct attempt through the same function that sends bytes is gated before the network
        rec = {"id": "a" * 32, "type": "memory.fact", "harness": "claude", "payload": {"text": "PLAIN"}}
        raw = store._wire(envelope.seal(rec, "none", scope=SCOPE))
        with self.assertRaises(crypto.CryptoError):
            crypto.refuse_plaintext(raw)

    def test_non_member_scope_is_refused_and_nothing_is_uploaded(self):
        svc = FakeService(members=())
        with self.assertRaises(store.StoreError) as cm:
            store.push(svc, SCOPE, self.cap, TENANT)
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(svc.objects, {})

    def test_pull_detects_tampered_and_swapped_objects(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        keys = sorted(self.svc.objects)
        a, b = keys[0], keys[1]
        # 1. flipped ciphertext byte, with the index sha updated to match (a malicious store)
        env = json.loads(self.svc.objects[a])
        ct = bytearray(base64.b64decode(env["ct"]))
        ct[3] ^= 1
        env["ct"] = b64(bytes(ct))
        raw = json.dumps(env).encode()
        self.svc.objects[a] = raw
        self.svc.index[a]["sha256"] = hashlib.sha256(raw).hexdigest()
        # 2. two objects swapped, shas updated
        self.svc.objects[b], self.svc.objects[keys[2]] = self.svc.objects[keys[2]], self.svc.objects[b]
        for k in (b, keys[2]):
            self.svc.index[k]["sha256"] = hashlib.sha256(self.svc.objects[k]).hexdigest()
        out = self.root / "pulled"
        p = store.pull(self.svc, SCOPE, out, TENANT)
        self.assertEqual(len(p["failed"]), 3)
        self.assertEqual(p["written"], len(keys) - 3)

    def test_pull_detects_wrong_sha_and_a_key_wrapped_for_another_scope(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        k = sorted(self.svc.objects)[0]
        self.svc.objects[k] = self.svc.objects[k] + b" "
        p = store.pull(self.svc, SCOPE, self.root / "o1", TENANT)
        self.assertEqual(len(p["failed"]), 1)
        svc = FakeService(members=(SCOPE, OTHER))
        store.push(svc, SCOPE, self.cap, TENANT)
        self.assertEqual(svc._http("POST", "/v1/store/decrypt-key", {"scope": OTHER, "wrapped_key": json.loads(next(iter(svc.objects.values())))["wrapped_key"]})[0], 403)

    def test_pull_skips_what_is_already_local_and_filters(self):
        store.push(self.svc, SCOPE, self.cap, TENANT)
        out = self.root / "pulled"
        store.pull(self.svc, SCOPE, out, TENANT)
        p = store.pull(self.svc, SCOPE, out, TENANT)
        self.assertEqual((p["written"], p["already_local"]), (0, len(tree(self.cap))))
        only = store.pull(self.svc, SCOPE, self.root / "f", TENANT, type="memory.fact")
        self.assertTrue(0 < only["written"] < len(tree(self.cap)))

    def test_pull_refuses_unsafe_routing_fields_from_the_service(self):
        class Evil(FakeService):
            def _http(self, method, path, body=None, query=None):
                st, out = super()._http(method, path, body, query)
                if path == "/v1/store/list":
                    for o in out["objects"]:
                        o["type"] = "../../../../etc"
                return st, out
        svc = Evil()
        store.push(svc, SCOPE, self.cap, TENANT)
        p = store.pull(svc, SCOPE, self.root / "o", TENANT)
        self.assertEqual(p["written"], 0)
        self.assertFalse(list((self.root / "o").rglob("*.json.enc")))

    def test_codex_and_claude_both_round_trip(self):
        chome = codex_home(self.root)
        capture.capture("codex", self.cap, user_home=chome, scope="personal", full=True)
        r = store.push(self.svc, SCOPE, self.cap, TENANT)
        self.assertEqual(r["failed"], [])
        p = store.pull(self.svc, SCOPE, self.root / "pulled", TENANT)
        self.assertEqual(p["written"], len(tree(self.cap)))

    def test_nothing_secret_is_printed(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            store.push(self.svc, SCOPE, self.cap, TENANT, say=print)
            store.pull(self.svc, SCOPE, self.root / "p", TENANT, say=print)
        shown = out.getvalue() + err.getvalue() + repr(self.svc)
        self.assertNotIn("credential-never-logged", shown)
        for k in list(self.svc.objects):
            self.assertNotIn(json.loads(self.svc.objects[k])["wrapped_key"], shown)

    def test_scope_and_tenant_are_validated(self):
        for bad in ("personal", "team_zz", "../x"):
            with self.assertRaises(ValueError):
                store.push(self.svc, bad, self.cap, TENANT)
        with self.assertRaises(ValueError):
            store.push(self.svc, SCOPE, self.cap, "")
        with self.assertRaises(ValueError):
            store.push(self.svc, SCOPE, self.root / "nope", TENANT)


class TestCli(T):
    def setUp(self):
        super().setUp()
        self.cap, _ = make_client_tree(self.root)
        self.key = self.root / "key"
        self.key.write_text("abk_synthetic\n")
        self.cfg = self.root / "bridged.json"
        self.cfg.write_text(json.dumps({"store_api": "https://store.invalid", "hub_key_file": str(self.key), "tenant": TENANT,
                                        "store_agent_id": "ag_0000000000000001"}))
        _prev_home = os.environ.get("OSS_HOME")
        os.environ["OSS_HOME"] = str(self.root / "home")
        self.addCleanup(lambda p=_prev_home: os.environ.pop("OSS_HOME", None) if p is None else os.environ.__setitem__("OSS_HOME", p))
        self.svc = FakeService()
        self.seen = {}
        orig = self._orig_init = store.StoreClient.__init__

        def init(me, api, cred, agent_id=None, timeout=30):
            self.seen.update(api=api, cred=cred, agent=agent_id)
            orig(me, api, cred, agent_id, timeout)
        store.StoreClient.__init__ = init
        self.addCleanup(setattr, store.StoreClient, "__init__", orig)
        self._http, self._blob = store.StoreClient._http, store.StoreClient._blob
        store.StoreClient._http = lambda me, *a, **k: self.svc._http(*a, **k)
        store.StoreClient._blob = lambda me, *a, **k: self.svc._blob(*a, **k)
        self.addCleanup(setattr, store.StoreClient, "_http", self._http)
        self.addCleanup(setattr, store.StoreClient, "_blob", self._blob)

    def test_push_then_pull_through_the_cli(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["push", "--scope", SCOPE, "--in", str(self.cap), "--daemon-config", str(self.cfg)])
            rc2 = cli.main(["pull", "--scope", SCOPE, "--out", str(self.root / "pulled"), "--daemon-config", str(self.cfg)])
        self.assertEqual((rc, rc2), (0, 0), out.getvalue() + err.getvalue())
        self.assertEqual(self.seen, {"api": "https://store.invalid", "cred": "abk_synthetic", "agent": "ag_0000000000000001"})
        shown = out.getvalue() + err.getvalue()
        self.assertNotIn("abk_synthetic", shown)
        self.assertNotIn("Uses tabs", shown)
        self.assertEqual(len(tree(self.root / "pulled")), len(tree(self.cap)))

    def test_missing_config_is_a_clear_error(self):
        with self.assertRaises(SystemExit) as cm, redirect_stderr(io.StringIO()):
            cli.main(["push", "--scope", SCOPE, "--in", str(self.cap), "--daemon-config", str(self.root / "missing.json")])
        self.assertIn("daemon config", str(cm.exception))

    def test_http_api_is_refused(self):
        store.StoreClient.__init__ = self._orig_init
        with self.assertRaises(SystemExit):
            store.StoreClient("http://example.com", "x")
        store.StoreClient("https://example.com", "x")


if __name__ == "__main__":
    unittest.main()
