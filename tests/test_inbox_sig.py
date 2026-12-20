"""REF-SIG-01: one signer. The fixture macs are the bytes oss-client already produced for the hosted service.

Nothing here is a secret: the key is bytes 0..31. The hex is written out, not taken from a fresh call and compared
to itself. tests/test_inbox_hmac.py stays as it was; this file only adds the pin and the re-export checks.
"""
import json, os, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_bridged import load_mcp  # noqa: E402
import bridged as b  # noqa: E402
import oss.inbox_sig as sig  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "inbox_hmac"
KEY = bytes(range(32))
MACS = {
    "m0000001": "fd2fd253bba40922b3d187f32e1203105c02bdc5364a01294796cad5aad78b32",
    "m0000002": "dc4f553183b42f7daaa285d62f9eef64fc962be7bc4ba534423c642f7599dce7",
    "m0000003": "c75f4ebfddf6deb5a7f0bca24b97f33f9acc2d0ebfc5d911cc0e6acfbf785d6c",
}
CANON = b'["oss-inbox-v1","a","b","c","d",1.5,2]'


class FixtureMac(unittest.TestCase):
    def test_known_key_and_records_produce_these_macs(self):
        recs = [json.loads(line) for line in (FIX / "inbox.ndjson").read_text().splitlines() if line]
        self.assertEqual([r["id"] for r in recs], list(MACS))
        keyfile = json.loads((FIX / "key.json").read_text())
        self.assertEqual(bytes.fromhex(keyfile["key"]), KEY)
        self.assertEqual(keyfile["v"], sig.KEY_VERSION)
        self.assertEqual(keyfile["legacy"], {})
        for rec in recs:
            self.assertEqual(rec["mac"], MACS[rec["id"]])
            self.assertEqual(sig.inbox_mac(KEY, rec), MACS[rec["id"]])
            self.assertEqual(b.inbox_mac(KEY, rec), MACS[rec["id"]])
            self.assertTrue(sig.inbox_rec_ok(KEY, rec, "fixture-agent"))

    def test_canonical_array_is_this_byte_string(self):
        rec = {"id": "a", "from": "b", "to": "c", "text": "d", "at": 1.5, "seq": 2}
        mcp = load_mcp()
        self.assertEqual(sig.inbox_canon(rec), CANON)
        self.assertEqual(b.inbox_canon(rec), CANON)
        self.assertEqual(mcp.inbox_canon(rec), CANON)
        self.assertEqual(sig.INBOX_MAC_LABEL, "oss-inbox-v1")
        self.assertEqual(b.INBOX_MAC_LABEL, mcp.INBOX_MAC_LABEL)

    def test_call_sites_are_the_same_functions(self):
        from oss import bridged as packaged
        mcp = load_mcp()
        self.assertIs(b.inbox_mac, sig.inbox_mac)
        self.assertIs(packaged.inbox_mac, sig.inbox_mac)
        self.assertIs(b.inbox_canon, sig.inbox_canon)
        self.assertIs(b.inbox_rec_ok, sig.inbox_rec_ok)
        self.assertIs(b.InboxKeyError, sig.InboxKeyError)
        self.assertIs(b.read_inbox_key, sig.read_inbox_key)
        self.assertIs(b.ensure_inbox_key, sig.ensure_inbox_key)
        self.assertIs(b.inbox_key_path, sig.inbox_key_path)
        self.assertIs(mcp.inbox_canon, sig.inbox_canon)
        self.assertIs(mcp.inbox_rec_ok, sig.inbox_rec_ok)
        self.assertIs(mcp.InboxKeyError, sig.InboxKeyError)
        self.assertIs(packaged.ensure_inbox_key, sig.ensure_inbox_key)

    def test_pull_path_helpers_stay_separate(self):
        mcp = load_mcp()
        self.assertEqual(b.pull_path_of("/x/bt-finops.jsonl"), mcp.pull_path_of("/x/bt-finops.jsonl"))
        self.assertEqual(b.pull_path_of("~/a.jsonl"), "~/a.pull.jsonl")
        self.assertNotEqual(mcp.pull_path_of("~/a.jsonl"), b.pull_path_of("~/a.jsonl"))

    def test_the_two_readers_keep_their_own_key_messages(self):
        mcp = load_mcp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        inbox = Path(tmp.name) / "inbox.jsonl"
        inbox.write_text("")
        kp = Path(str(inbox) + ".key")
        self.assertIsNone(b.read_inbox_key(str(kp)))
        with mock.patch.dict(os.environ, {"AB_INBOX_SIGNED": "1", "AB_AGENT": "agent-a"}):
            with self.assertRaises(mcp.InboxKeyError) as cm:
                mcp.Verifier.load(str(inbox), "inbox")
        self.assertEqual(str(cm.exception), "inbox key is missing; re-run `oss join --agent agent-a`")
        kp.write_text("{")
        os.chmod(kp, 0o600)
        with self.assertRaises(b.InboxKeyError) as cm:
            b.read_inbox_key(str(kp))
        self.assertEqual(str(cm.exception), "inbox key file is corrupt")
        with self.assertRaises(mcp.InboxKeyError) as cm:
            mcp.Verifier.load(str(inbox), "inbox")
        self.assertEqual(str(cm.exception), "inbox key file is corrupt; re-run `oss join`")
        kp.write_text(json.dumps({"v": 1, "key": KEY.hex(), "legacy": {}}))
        os.chmod(kp, 0o640)
        with self.assertRaises(b.InboxKeyError) as cm:
            b.read_inbox_key(str(kp))
        self.assertEqual(str(cm.exception), "inbox key is not an owner-only regular file")
        with self.assertRaises(mcp.InboxKeyError) as cm:
            mcp.Verifier.load(str(inbox), "inbox")
        self.assertEqual(str(cm.exception), "inbox key is not an owner-only regular file; re-run `oss join`")
        os.chmod(kp, 0o600)
        loaded = b.read_inbox_key(str(kp))
        self.assertEqual(loaded["key"], KEY)
        self.assertEqual(mcp.Verifier.load(str(inbox), "inbox").key, KEY)
