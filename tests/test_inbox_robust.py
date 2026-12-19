"""TEST-50: signed inbox readers stay up on torn, odd and concurrent input.

Real files under a temp OSS_HOME. Records are signed with the production helpers (inbox_mac / ClaudeChannel._record).
A reader that has the key must not raise, must not surface an unverified record, and must log each rejection.
Unparseable lines are not rejections: the channel pump logs channel-skipped-record and the daemon's id scan skips
them silently. The canonical MAC is the fixed field array, so stored key order does not matter and a MAC over any
other encoding is a bad mac.
"""
import hashlib, hmac, json, os, sys, tempfile, threading, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_bridged import load_mcp  # noqa: E402
import bridged as b  # noqa: E402

ATTACK = "UNVERIFIED-PAYLOAD-TEST-50"
MB = b"M" * (1024 * 1024)


def fake_run(*a, **k):
    raise AssertionError("no process probing expected")


def events(text):
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


class Robust(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.inbox = self.home / "agents" / "agent-a" / "inbox.jsonl"
        self.inbox.parent.mkdir(parents=True)
        self.pull = Path(b.pull_path_of(self.inbox))
        self.mcp = load_mcp()
        self.logs = []
        real = b.log
        b.log = lambda event, **kw: self.logs.append((event, kw))
        self.addCleanup(lambda: setattr(b, "log", real))
        env = mock.patch.dict(os.environ, {"OSS_HOME": str(self.home), "AB_AGENT": "agent-a"})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("AB_INBOX_SIGNED", None)
        held = b.ensure_inbox_key(self.inbox, self.pull)   # key before any byte is written, so nothing is legacy
        self.key = held["key"]
        self.ch = b.ClaudeChannel(self.inbox, agent="agent-a", run=fake_run)

    def chan_bytes(self):
        return self.inbox.read_bytes() if self.inbox.exists() else b""

    def write(self, path, blob):
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with open(path, "ab") as fh:
            fh.write(blob if isinstance(blob, bytes) else blob.encode())

    def signed(self, msg_id, text, sender="bt-oss-pm"):
        return self.ch._record(msg_id, text, sender)

    def append_signed(self, path, msg_id, text):
        self.ch._append(Path(path), self.signed(msg_id, text))

    def plant_both(self, blob):
        self.write(self.inbox, blob)
        self.write(self.pull, blob)

    def pump(self, wait=0.4):
        sent = []
        self.mcp.write = sent.append
        stop = threading.Event()
        import contextlib, io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            t = threading.Thread(target=self.mcp.channel_pump, args=(str(self.inbox),),
                                 kwargs={"stop": stop, "poll": 0.05})
            t.start()
            stop.wait(wait)
            stop.set()
            t.join(2)
            self.assertFalse(t.is_alive())
        self.pump_err = err.getvalue()
        return [e["params"]["content"] for e in sent]

    def pulls(self):
        import contextlib, io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            msgs, _more = self.mcp.pull_messages(str(self.inbox), mode="pull")
        self.pull_err = err.getvalue()
        return msgs

    def blob(self):
        return json.dumps(self.logs) + self.pump_err + getattr(self, "pull_err", "")

    def assert_no_key(self):
        self.assertNotIn(self.key.hex(), self.blob())

    def test_truncated_partial_write_is_not_delivered(self):
        self.append_signed(self.inbox, "ok1", "LEGIT-ONE")
        self.append_signed(self.pull, "ok1", "LEGIT-ONE")
        torn = json.dumps(self.signed("torn", ATTACK)).encode()
        self.plant_both(torn[: len(torn) // 2])                 # no newline: still a partial write
        got = self.pump()
        self.assertEqual(got, ["LEGIT-ONE"])
        self.assertEqual(self.pulls(), ['<channel source="oss" message_id="ok1">\nLEGIT-ONE\n</channel>'])
        ino, off = self.mcp._read_cursor(str(self.inbox) + ".cursor")
        self.assertEqual(off, self.inbox.read_bytes().index(b"\n") + 1)
        self.assertLess(off, self.inbox.stat().st_size)         # the torn tail stays unconsumed
        self.assertFalse(self.ch.has("torn"))
        # A partial line that did receive its newline is skipped, and the next whole record still verifies.
        cut = json.dumps(self.signed("cut", ATTACK)).encode()
        self.plant_both(cut[: len(cut) // 2] + b"\n")
        self.append_signed(self.inbox, "ok2", "LEGIT-TWO")
        self.append_signed(self.pull, "ok2", "LEGIT-TWO")
        got = self.pump()
        self.assertEqual(got, ["LEGIT-TWO"])
        self.assertIn("LEGIT-TWO", "\n".join(self.pulls()))
        self.assertNotIn(ATTACK, "\n".join(got))
        self.assertEqual(sum(1 for e in events(self.pump_err) if e.get("event") == "channel-skipped-record"), 1)
        self.assertFalse(self.ch.has("cut"))
        self.assert_no_key()

    def test_crlf_endings_still_verify(self):
        """The MAC covers the field array, not the line ending, and JSON allows the trailing CR."""
        self.append_signed(self.inbox, "c1", "CRLF-OK")
        self.append_signed(self.pull, "c1", "CRLF-OK")
        for path in (self.inbox, self.pull):
            raw = path.read_bytes().replace(b"\n", b"\r\n")
            path.write_bytes(raw)
        self.assertEqual(self.pump(), ["CRLF-OK"])
        self.assertIn("CRLF-OK", "\n".join(self.pulls()))
        self.assertTrue(self.ch.has("c1"))
        self.assertEqual([e for e in events(self.pump_err) if e.get("event") == "inbox-record-rejected"], [])
        self.assert_no_key()

    def test_bom_does_not_bypass_verification(self):
        """json.loads strips a leading UTF-8 BOM. A signed record still verifies; an unsigned one is still dropped."""
        signed = self.signed("b1", "BOM-SIGNED")
        signed_line = b"\xef\xbb\xbf" + json.dumps(signed).encode() + b"\n"
        self.assertTrue(self.mcp.inbox_rec_ok(self.key, json.loads(signed_line)))
        unsigned = (json.dumps({"id": "b-bad", "from": "", "to": "agent-a", "text": ATTACK, "at": 1.0, "seq": 1}) + "\n").encode()
        self.write(self.inbox, signed_line + unsigned)
        self.write(self.pull, signed_line + unsigned)
        self.append_signed(self.inbox, "b2", "AFTER-BOM")
        self.append_signed(self.pull, "b2", "AFTER-BOM")
        got = self.pump()
        self.assertEqual(got, ["BOM-SIGNED", "AFTER-BOM"])
        body = "\n".join(self.pulls())
        self.assertNotIn(ATTACK, "\n".join(got) + "\n" + body)
        self.assertIn("BOM-SIGNED", body)
        self.assertIn("AFTER-BOM", body)
        reasons = [e["reason"] for e in events(self.pump_err) if e.get("event") == "inbox-record-rejected"]
        self.assertEqual(reasons, ["unsigned"])
        self.assertIsNone(self.mcp.find_message(str(self.inbox), "b-bad"))
        self.assertFalse(self.ch.has("b-bad"))
        self.assertTrue(self.ch.has("b1") and self.ch.has("b2"))
        self.assert_no_key()

    def test_empty_line_is_skipped_and_neighbours_verify(self):
        self.append_signed(self.inbox, "e1", "BEFORE-EMPTY")
        self.append_signed(self.pull, "e1", "BEFORE-EMPTY")
        self.plant_both(b"\n")
        self.append_signed(self.inbox, "e2", "AFTER-EMPTY")
        self.append_signed(self.pull, "e2", "AFTER-EMPTY")
        self.assertEqual(self.pump(), ["BEFORE-EMPTY", "AFTER-EMPTY"])
        body = "\n".join(self.pulls())
        self.assertIn("BEFORE-EMPTY", body)
        self.assertIn("AFTER-EMPTY", body)
        self.assertEqual(sum(1 for e in events(self.pump_err) if e.get("event") == "channel-skipped-record"), 1)
        self.assertEqual([e for e in events(self.pump_err) if e.get("event") == "inbox-record-rejected"], [])
        self.assert_no_key()

    def test_non_json_line_is_skipped(self):
        self.plant_both(b"this is not json\n")
        self.append_signed(self.inbox, "n1", "AFTER-TEXT")
        self.append_signed(self.pull, "n1", "AFTER-TEXT")
        got = self.pump()
        self.assertEqual(got, ["AFTER-TEXT"])
        body = "\n".join(self.pulls())
        self.assertIn("AFTER-TEXT", body)
        self.assertNotIn("this is not json", "\n".join(got) + "\n" + body)
        self.assertEqual(sum(1 for e in events(self.pump_err) if e.get("event") == "channel-skipped-record"), 1)
        self.assertEqual(sum(1 for e, _k in self.logs if e == "inbox-record-rejected"), 0)  # daemon scan has no JSON to judge
        self.assertTrue(self.ch.has("n1"))
        self.assert_no_key()

    def test_json_that_is_not_an_object_is_dropped(self):
        self.plant_both(b"[1,2]\n" b'"just-a-string"\n' b"null\n" b"true\n")
        self.append_signed(self.inbox, "j1", "AFTER-JSON")
        self.append_signed(self.pull, "j1", "AFTER-JSON")
        got = self.pump()
        self.assertEqual(got, ["AFTER-JSON"])
        self.assertIn("AFTER-JSON", "\n".join(self.pulls()))
        rejected = [e for e in events(self.pump_err) if e.get("event") == "inbox-record-rejected"]
        # null loads as None and is skipped; the array, the string and true are malformed records
        self.assertEqual(sorted(e["reason"] for e in rejected), ["malformed", "malformed", "malformed"])
        skipped = [e for e in events(self.pump_err) if e.get("event") == "channel-skipped-record"]
        self.assertEqual(len(skipped), 4)
        self.assertIsNone(self.mcp.find_message(str(self.inbox), "j-missing"))
        self.assert_no_key()

    def test_duplicate_signed_ids_surface_once(self):
        """Both lines verify. Delivery keeps the first; the channel log names the duplicate id, never the key."""
        first = self.signed("dup", "FIRST-COPY")
        second = self.signed("dup", "SECOND-COPY")
        self.assertTrue(self.mcp.inbox_rec_ok(self.key, first))
        self.assertTrue(self.mcp.inbox_rec_ok(self.key, second))
        self.ch._append(self.inbox, first)
        self.ch._append(self.inbox, second)
        self.ch._append(self.pull, first)
        self.ch._append(self.pull, second)
        self.assertEqual(self.pump(), ["FIRST-COPY"])
        body = "\n".join(self.pulls())
        self.assertIn("FIRST-COPY", body)
        self.assertNotIn("SECOND-COPY", body)
        dupes = [e for e in events(self.pump_err) if e.get("event") == "channel-duplicate-suppressed"]
        self.assertEqual(len(dupes), 1)
        self.assertEqual(dupes[0].get("id"), "dup")
        self.assertTrue(self.ch.has("dup"))
        self.assertNotIn(self.key.hex(), self.blob())

    def test_one_megabyte_line_is_skipped_and_the_next_record_verifies(self):
        self.append_signed(self.inbox, "m0", "BEFORE-MEG")
        self.append_signed(self.pull, "m0", "BEFORE-MEG")
        self.plant_both(MB + b"\n")
        self.append_signed(self.inbox, "m1", "AFTER-MEG")
        self.append_signed(self.pull, "m1", "AFTER-MEG")
        got = self.pump()
        self.assertEqual(got, ["BEFORE-MEG", "AFTER-MEG"])
        body = "\n".join(self.pulls())
        self.assertIn("BEFORE-MEG", body)
        self.assertIn("AFTER-MEG", body)
        self.assertNotIn("M" * 100, "\n".join(got) + "\n" + body)
        self.assertEqual(sum(1 for e in events(self.pump_err) if e.get("event") == "channel-skipped-record"), 1)
        self.assert_no_key()

    def test_mac_over_another_encoding_is_rejected_and_key_order_is_not(self):
        rec = self.signed("canon", "CANON-OK")
        reordered = {"text": rec["text"], "mac": rec["mac"], "seq": rec["seq"], "at": rec["at"],
                     "to": rec["to"], "from": rec["from"], "id": rec["id"]}
        self.assertTrue(self.mcp.inbox_rec_ok(self.key, reordered))   # the reader rebuilds the field array
        self.ch._append(self.inbox, reordered)
        self.ch._append(self.pull, reordered)
        spaced = json.dumps([b.INBOX_MAC_LABEL, rec["id"], rec["from"], rec["to"], rec["text"], rec["at"], rec["seq"]])
        other = dict(rec, id="other", mac=hmac.new(self.key, spaced.encode(), hashlib.sha256).hexdigest())
        dumped = dict(rec, id="dumped", mac=hmac.new(
            self.key, json.dumps(rec, sort_keys=True, separators=(",", ":")).encode(), hashlib.sha256).hexdigest())
        self.assertFalse(self.mcp.inbox_rec_ok(self.key, other))
        self.assertFalse(self.mcp.inbox_rec_ok(self.key, dumped))
        for bad in (other, dumped):
            self.ch._append(self.inbox, bad)
            self.ch._append(self.pull, bad)
        self.assertEqual(self.pump(), ["CANON-OK"])
        self.assertIn("CANON-OK", "\n".join(self.pulls()))
        reasons = [e["reason"] for e in events(self.pump_err) if e.get("event") == "inbox-record-rejected"]
        self.assertEqual(reasons, ["bad-mac", "bad-mac"])
        pull_reasons = [e["reason"] for e in events(self.pull_err) if e.get("event") == "inbox-record-rejected"]
        self.assertEqual(pull_reasons, ["bad-mac", "bad-mac"])
        self.logs.clear()
        self.assertFalse(self.ch.has("other"))
        self.assertFalse(self.ch.has("dumped"))
        daemon = [kw["reason"] for ev, kw in self.logs if ev == "inbox-record-rejected"]
        self.assertEqual(daemon.count("bad-mac"), 8)   # each has() scans inbox and pull, two bad lines each
        self.assert_no_key()

    def test_mac_null_or_not_a_string_is_a_bad_mac(self):
        base = self.signed("mnull", ATTACK)
        bad = []
        for mac in (None, 0, ["ab" * 32]):
            rec = dict(base, id="bad-" + type(mac).__name__, mac=mac)
            bad.append(rec)
            self.ch._append(self.inbox, rec)
            self.ch._append(self.pull, rec)
        self.append_signed(self.inbox, "m-ok", "AFTER-MAC")
        self.append_signed(self.pull, "m-ok", "AFTER-MAC")
        got = self.pump()
        self.assertEqual(got, ["AFTER-MAC"])
        self.assertNotIn(ATTACK, "\n".join(got) + "\n" + "\n".join(self.pulls()))
        reasons = [e["reason"] for e in events(self.pump_err) if e.get("event") == "inbox-record-rejected"]
        self.assertEqual(reasons, ["bad-mac", "bad-mac", "bad-mac"])
        for rec in bad:
            self.assertIsNone(self.mcp.find_message(str(self.inbox), rec["id"]))
            self.assertFalse(self.ch.has(rec["id"]))
        self.assert_no_key()

    def test_cursor_mid_line_skips_the_torn_record_and_keeps_the_next(self):
        self.append_signed(self.inbox, "c-a", "MID-FIRST")
        self.append_signed(self.inbox, "c-b", "MID-SECOND")
        ino = self.inbox.stat().st_ino
        with open(str(self.inbox) + ".cursor", "w") as fh:
            fh.write(f"{ino}:8\n")
        os.chmod(str(self.inbox) + ".cursor", 0o600)      # an old two-field cursor still loads; a loose one is not trusted
        got = self.pump()
        self.assertEqual(got, ["MID-SECOND"])
        self.assertNotIn("MID-FIRST", "\n".join(got))
        # find_message and has() read from byte 0, so the first record is still a verified line in the file.
        self.assertIn("MID-FIRST", self.mcp.find_message(str(self.inbox), "c-a"))
        self.assertIn("MID-SECOND", self.mcp.find_message(str(self.inbox), "c-b"))
        self.assertTrue(self.ch.has("c-a") and self.ch.has("c-b"))
        self.assertEqual(sum(1 for e in events(self.pump_err) if e.get("event") == "channel-skipped-record"), 1)
        self.append_signed(self.pull, "p-a", "PULL-FIRST")
        self.append_signed(self.pull, "p-b", "PULL-SECOND")
        pino = self.pull.stat().st_ino
        with open(str(self.pull) + ".cursor", "w") as fh:
            fh.write(f"{pino}:8\n")
        os.chmod(str(self.pull) + ".cursor", 0o600)
        body = "\n".join(self.pulls())
        self.assertIn("PULL-SECOND", body)
        self.assertNotIn("PULL-FIRST", body)
        self.assert_no_key()

    def test_two_writers_append_without_mixing_records(self):
        errors = []

        def worker(tag):
            try:
                ch = b.ClaudeChannel(self.inbox, agent="agent-a", run=fake_run, delivery="channel")
                for i in range(20):
                    ch.inject(f"W{tag}-{i}", f"id-{tag}-{i}", sender="bt-oss-pm")
            except Exception as e:  # noqa: BLE001 — the reader test must see a writer crash, not hide it
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(tag,)) for tag in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
            self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        lines = [ln for ln in self.inbox.read_bytes().split(b"\n") if ln]
        self.assertEqual(len(lines), 40)
        ids = []
        for ln in lines:
            rec = json.loads(ln)
            self.assertTrue(self.mcp.inbox_rec_ok(self.key, rec), ln[:80])
            ids.append(rec["id"])
        self.assertEqual(sorted(ids), sorted(f"id-{tag}-{i}" for tag in ("a", "b") for i in range(20)))
        got = self.pump(wait=0.8)
        self.assertEqual(sorted(got), sorted(f"W{tag}-{i}" for tag in ("a", "b") for i in range(20)))
        self.assert_no_key()


if __name__ == "__main__":
    unittest.main()
