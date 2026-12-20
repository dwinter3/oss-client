"""TEST-INBOX-XREPO-01b: oss-client's own inbox readers accept the fixture set that the hosted service's readers accept (hosted-service #414).

tests/fixtures/inbox-xrepo/ is vendored from the hosted service repo (README: commit and sha256 per file). The key is SYNTHETIC (bytes 100..131). Every oss-client
reader of inbox records must accept every expected MAC and legacy digest: oss/inbox_sig.py (inbox_rec_ok, inbox_mac, reject_reason, digest_prefix),
the channel pump's Verifier (oss/oss_mcp.py) and the daemon's delivery check ClaudeChannel.has (oss/bridged.py). A one-byte change to a record, a key
byte, an expected MAC, a legacy byte or the slot digest makes each reader disagree. Offline: temp files only; no Keychain, no network, no real key."""
import contextlib, hashlib, json, os, re, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[0] / "oss"))
sys.path.insert(0, str(HERE.parent))
from test_bridged import load_mcp  # noqa: E402
import bridged as b  # noqa: E402
import oss.inbox_sig as sig  # noqa: E402

FIX = HERE / "fixtures" / "inbox-xrepo"
mcp = load_mcp()


def vendored_hashes():
    rows = re.findall(r"^\| `([^`]+)` \| `([0-9a-f]{64})` \|$", (FIX / "README.md").read_text(), re.M)
    return {name: digest for name, digest in rows}


def _drift_message(name):
    return (f"tests/fixtures/inbox-xrepo/{name} no longer matches the sha256 in its README. Re-vendor tests/fixtures/inbox-xrepo/ from the hosted service repo "
            "(do not edit it by hand), then update the commit and the table in the README.")


class Drift(unittest.TestCase):
    def test_the_vendored_files_match_the_readme(self):
        want = vendored_hashes()
        self.assertEqual(sorted(want), ["expected.json", "gen.py", "inbox.ndjson", "key.json", "legacy.ndjson"])
        for name, digest in want.items():
            with self.subTest(file=name):
                self.assertEqual(hashlib.sha256((FIX / name).read_bytes()).hexdigest(), digest, _drift_message(name))

    def test_a_changed_byte_is_reported_with_the_re_vendor_instruction(self):
        real = (FIX / "inbox.ndjson").read_bytes()
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "inbox.ndjson"
            p.write_bytes(real[:10] + bytes([real[10] ^ 1]) + real[11:])
            self.assertNotEqual(hashlib.sha256(p.read_bytes()).hexdigest(), vendored_hashes()["inbox.ndjson"])
        self.assertIn("Re-vendor", _drift_message("inbox.ndjson"))

    def test_the_readme_names_the_source_commit(self):
        self.assertIn("b83dd76", (FIX / "README.md").read_text())


EXPECTED = json.loads((FIX / "expected.json").read_text())
AGENT = EXPECTED["agent"]
LINES = [json.loads(x) for x in (FIX / "inbox.ndjson").read_text(encoding="utf-8").split("\n") if x]   # not splitlines(): a record holds a raw U+2028
KEY = json.loads((FIX / "key.json").read_text())


def flip(text, i=0):
    return text[:i] + ("b" if text[i] == "a" else "a") + text[i + 1:]


class Workspace:
    """A temp inbox next to a copy of the fixture key file (mode 0600); the slot inode is the real one when a legacy file is used."""

    def __init__(self, key=None, legacy_bytes=None, slot=None):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.inbox = self.dir / "inbox.jsonl"
        self.inbox.write_bytes(legacy_bytes) if legacy_bytes is not None else self.inbox.write_text("")
        kj = json.loads(json.dumps(KEY if key is None else key))
        if legacy_bytes is not None:
            kj["legacy"]["inbox"][0] = os.stat(self.inbox).st_ino
            if slot is not None:
                kj["legacy"]["inbox"] = [kj["legacy"]["inbox"][0], *slot]
        self.keyfile = Path(sig.inbox_key_path(self.inbox))
        self.keyfile.write_text(json.dumps(kj))
        os.chmod(self.keyfile, 0o600)

    def close(self):
        self.tmp.cleanup()


@contextlib.contextmanager
def workspace(**kw):
    w = Workspace(**kw)
    try:
        yield w
    finally:
        w.close()


# ---- the readers: each takes a Workspace and a record (with its mac) and says whether it would deliver it
def reader_shared(w, rec):
    key = bytes.fromhex(json.loads(w.keyfile.read_text())["key"])
    return sig.inbox_rec_ok(key, rec, AGENT) and sig.inbox_mac(key, rec) == rec.get("mac")


def reader_reject_reason(w, rec):
    k = sig.read_inbox_key(str(w.keyfile))
    return sig.reject_reason(k["key"], k["legacy"], "inbox", AGENT, rec, 1, 0) is None


def reader_pump(w, rec):
    with mock.patch.dict(os.environ, {"AB_AGENT": AGENT}):
        return mcp.Verifier.load(str(w.inbox), "inbox").reject_reason(rec, 1, 0) is None


def reader_daemon(w, rec):
    w.inbox.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(w.keyfile, 0o600)
    with mock.patch.object(b, "log", lambda *a, **k: None):
        return b.ClaudeChannel(w.inbox, agent=AGENT).has(rec["id"])


READERS = {"inbox_sig.inbox_rec_ok": reader_shared, "inbox_sig.reject_reason": reader_reject_reason, "oss_mcp Verifier": reader_pump,
           "bridged ClaudeChannel.has": reader_daemon}
MAC_FUNCS = {"inbox_sig": sig.inbox_mac, "bridged": b.inbox_mac}


def parity(reader, lines=LINES, macs=None, key=None):
    """Indices of the fixture lines the reader does NOT accept when each carries the expected MAC. Empty means parity."""
    macs = EXPECTED["macs"] if macs is None else macs
    bad = []
    for i, (line, mac) in enumerate(zip(lines, macs)):
        with workspace(key=key) as w:
            if not reader(w, {**line, "mac": mac}):
                bad.append(i)
    return bad


class Fixture(unittest.TestCase):
    def test_the_fixture_is_the_documented_shape(self):
        self.assertEqual(len(LINES), 5)
        self.assertEqual([l["mac"] for l in LINES], EXPECTED["macs"])
        self.assertEqual(EXPECTED["label"], sig.INBOX_MAC_LABEL)
        self.assertEqual(bytes.fromhex(KEY["key"]), bytes(range(100, 132)))      # synthetic: nothing real
        self.assertEqual([len(KEY["legacy"]["inbox"]), len(KEY["legacy"]["pull"])], [3, 3])
        self.assertEqual(KEY["legacy"]["inbox"][1:], [EXPECTED["legacy_size"], EXPECTED["legacy_digests"][str(EXPECTED["legacy_size"])]])

    def test_every_mac_function_computes_the_expected_mac_for_every_line(self):
        key = bytes.fromhex(KEY["key"])
        for name, fn in MAC_FUNCS.items():
            with self.subTest(fn=name):
                self.assertEqual([fn(key, {k: v for k, v in l.items() if k != "mac"}) for l in LINES], EXPECTED["macs"])


class Positive(unittest.TestCase):
    def test_every_reader_accepts_every_expected_mac(self):
        for name, reader in READERS.items():
            with self.subTest(reader=name):
                self.assertEqual(parity(reader), [], name)

    def test_legacy_digests_match_the_expected_ones_for_every_prefix(self):
        data = (FIX / "legacy.ndjson").read_bytes()
        for end in EXPECTED["legacy_ends"]:
            with workspace(legacy_bytes=data) as w:
                self.assertEqual(sig.digest_prefix(w.inbox, end), EXPECTED["legacy_digests"][str(end)], end)
        with workspace(legacy_bytes=data) as w:
            self.assertEqual(sig.digest_prefix(w.inbox, 0), EXPECTED["empty_digest"])

    def test_the_pump_and_reject_reason_allow_each_legacy_line_under_the_three_item_slot(self):
        data = (FIX / "legacy.ndjson").read_bytes()
        recs = [json.loads(x) for x in data.decode().split("\n")[:-1]]
        for i, end in enumerate(EXPECTED["legacy_ends"]):
            with self.subTest(line=i), workspace(legacy_bytes=data) as w:
                ino = os.stat(w.inbox).st_ino
                with mock.patch.dict(os.environ, {"AB_AGENT": AGENT}):
                    v = mcp.Verifier.load(str(w.inbox), "inbox")
                self.assertIsNone(v.reject_reason(recs[i], ino, end, str(w.inbox), len(data)))
            with workspace(legacy_bytes=data) as w:
                k = sig.read_inbox_key(str(w.keyfile))
                self.assertIsNone(sig.reject_reason(k["key"], k["legacy"], "inbox", AGENT, recs[i], os.stat(w.inbox).st_ino, end, str(w.inbox), len(data), str(w.keyfile)))


class Negative(unittest.TestCase):
    def test_a_one_byte_change_to_a_line_breaks_every_reader(self):
        changed = [dict(l) for l in LINES]
        changed[0]["text"] = flip(changed[0]["text"], 6)
        for name, reader in READERS.items():
            with self.subTest(reader=name):
                self.assertEqual(parity(reader, lines=changed), [0], name)

    def test_a_one_byte_change_to_the_key_breaks_every_reader(self):
        bad_key = json.loads(json.dumps(KEY))
        bad_key["key"] = bad_key["key"][:63] + ("0" if bad_key["key"][63] != "0" else "1")
        for name, reader in READERS.items():
            with self.subTest(reader=name):
                self.assertEqual(parity(reader, key=bad_key), list(range(len(LINES))), name)

    def test_a_one_byte_change_to_an_expected_mac_is_reported_by_every_reader(self):
        macs = list(EXPECTED["macs"])
        macs[3] = macs[3][:10] + ("a" if macs[3][10] != "a" else "b") + macs[3][11:]
        for name, reader in READERS.items():
            with self.subTest(reader=name):
                self.assertEqual(parity(reader, macs=macs), [3], name)

    def test_a_changed_legacy_byte_or_slot_digest_is_refused(self):
        data = (FIX / "legacy.ndjson").read_bytes()
        rec = json.loads(data.decode().split("\n")[0])
        tampered = bytearray(data)
        tampered[20] ^= 0x01
        bad_digest = EXPECTED["legacy_digests"][str(len(data))]
        bad_digest = ("0" if bad_digest[0] != "0" else "1") + bad_digest[1:]
        for what, kw in (("file byte", {"legacy_bytes": bytes(tampered)}), ("slot digest", {"legacy_bytes": data, "slot": [len(data), bad_digest]})):
            with workspace(**kw) as w:
                ino, end = os.stat(w.inbox).st_ino, EXPECTED["legacy_ends"][0]
                with mock.patch.dict(os.environ, {"AB_AGENT": AGENT}):
                    v = mcp.Verifier.load(str(w.inbox), "inbox")
                self.assertEqual(v.reject_reason(rec, ino, end, str(w.inbox), len(data)), "unsigned", f"pump, {what}")
            with workspace(**kw) as w:
                k = sig.read_inbox_key(str(w.keyfile))
                self.assertEqual(sig.reject_reason(k["key"], k["legacy"], "inbox", AGENT, rec, os.stat(w.inbox).st_ino, end, str(w.inbox), len(data), str(w.keyfile)),
                                 "unsigned", f"reject_reason, {what}")


class Canary(unittest.TestCase):
    def test_a_reader_with_a_different_mac_algorithm_fails_parity(self):
        def sha1_ok(key, rec, expect_to=None):
            import hmac
            return hmac.compare_digest(rec.get("mac", ""), hmac.new(key, sig.inbox_canon(rec), hashlib.sha1).hexdigest())
        with mock.patch.object(sig, "inbox_rec_ok", sha1_ok):
            self.assertEqual(parity(reader_shared), list(range(len(LINES))))
            self.assertEqual(parity(reader_reject_reason), list(range(len(LINES))))


if __name__ == "__main__":
    unittest.main()
