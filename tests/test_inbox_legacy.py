"""SEC-INBOX-LEGACY-01: a truncate keeps the inode, so an unsigned refill of the old byte range must not be legacy."""
import json
import os
import stat
from pathlib import Path

from test_inbox_hmac import FORGED, Base


class LegacyHole(Base):
    def _legacy_then_key(self):
        self.append(self.inbox, {"id": "old1", "text": "from before " + ("x" * 200)})
        self.append(self.pull, {"id": "old2", "text": "pull before " + ("y" * 200)})
        self.chan().inject("after", "m1")
        self.key_path = str(self.inbox) + ".key"
        self.key_hex = json.loads(Path(self.key_path).read_text())["key"]

    def _truncate_and_refill(self, path, text):
        size = path.stat().st_size
        path.write_bytes(b"")
        rec = {"id": "evil", "text": text}
        line = (json.dumps(rec) + "\n").encode()
        self.assertLess(len(line), size)
        path.write_bytes(line)
        return rec

    def test_truncate_then_append_is_dropped_on_every_reader(self):
        self._legacy_then_key()
        self._truncate_and_refill(self.inbox, FORGED)
        self._truncate_and_refill(self.pull, FORGED)
        self.assertFalse(any(FORGED in g for g in self.pump()))
        self.assertFalse(self.chan().has("evil"))
        self.assertFalse(any(FORGED in m for m in self.pulls()))
        ver = self.mcp.Verifier.load(str(self.inbox), "inbox")
        st = self.inbox.stat()
        why = ver.reject_reason({"id": "evil", "text": FORGED}, st.st_ino, st.st_size, self.inbox, st.st_size)
        self.assertEqual(why, "unsigned")

    def test_replace_then_append_is_dropped(self):
        self._legacy_then_key()
        kept = self.inbox.read_bytes()
        self.inbox.rename(self.d / "a" / "rotated")
        line = (json.dumps({"id": "evil", "text": FORGED}) + "\n").encode()
        self.inbox.write_bytes(line)
        self.assertNotEqual(self.inbox.stat().st_ino, os.stat(self.d / "a" / "rotated").st_ino)
        self.assertFalse(any(FORGED in g for g in self.pump()))
        self.assertFalse(self.chan().has("evil"))
        self.assertGreater(len(kept), 0)

    def test_same_length_rewrite_is_dropped(self):
        self._legacy_then_key()
        raw = self.inbox.read_bytes()
        # Keep the byte length. The first line is the legacy record; replace its text in place.
        forged = raw.replace(b"from before", b"from XXXXXX")
        self.assertEqual(len(forged), len(raw))
        self.inbox.write_bytes(forged)
        self.assertFalse(any("from XXXXXX" in g for g in self.pump()))
        self.assertFalse(self.chan().has("old1"))

    def test_genuine_legacy_is_delivered_before_any_truncation(self):
        self._legacy_then_key()
        got = self.pump()
        self.assertTrue(any("from before" in g for g in got))
        self.assertTrue(any("after" in g for g in got))
        self.assertTrue(any("pull before" in m for m in self.pulls()))

    def test_old_slot_without_a_digest_still_loads_until_the_file_shrinks(self):
        self._legacy_then_key()
        doc = json.loads(Path(self.key_path).read_text())
        ino, size = doc["legacy"]["inbox"][0], doc["legacy"]["inbox"][1]
        doc["legacy"]["inbox"] = [ino, size]          # the pre-digest shape
        doc["legacy"]["pull"] = doc["legacy"]["pull"][:2]
        Path(self.key_path).write_text(json.dumps(doc))
        got = self.pump()
        self.assertTrue(any("from before" in g for g in got))
        # An empty digest is not a content match, even on the original bytes. Leave the file long.
        doc["legacy"]["inbox"] = [ino, size, ""]
        Path(self.key_path).write_text(json.dumps(doc))
        ver = self.mcp.Verifier.load(str(self.inbox), "inbox")
        why = ver.reject_reason(
            {"id": "old1", "text": "from before " + ("x" * 200)}, ino, size, str(self.inbox), self.inbox.stat().st_size)
        self.assertEqual(why, "unsigned")
        held = json.loads(Path(self.key_path).read_text())
        self.assertEqual(held["legacy"]["inbox"], [ino, size, ""])
        # Restore the two-item slot and show a shrink drops it. The file is still longer than the refill.
        doc["legacy"]["inbox"] = [ino, size]
        Path(self.key_path).write_text(json.dumps(doc))
        self._truncate_and_refill(self.inbox, FORGED)
        self.assertFalse(any(FORGED in g for g in self.pump()))
        after = json.loads(Path(self.key_path).read_text())
        self.assertEqual(after["key"], self.key_hex)
        self.assertNotIn("inbox", after["legacy"])
        self.assertIn("pull", after["legacy"])
        self.assertEqual(stat.S_IMODE(os.stat(self.key_path).st_mode), 0o600)

    def test_shrink_below_the_cursor_drops_the_slot_when_the_prefix_still_matches(self):
        self._legacy_then_key()
        doc = json.loads(Path(self.key_path).read_text())
        rec_size = doc["legacy"]["inbox"][1]
        pull_size = doc["legacy"]["pull"][1]
        inbox_prefix = self.inbox.read_bytes()[:rec_size]
        pull_prefix = self.pull.read_bytes()[:pull_size]
        self.pump()
        self.append(self.pull, {"id": "extra", "text": "z" * 80})
        self.assertTrue(any("pull before" in m for m in self.pulls()))
        # Back to the recorded prefix: size is not under the allowance, but it is under the saved cursor.
        self.inbox.write_bytes(inbox_prefix)
        self.pull.write_bytes(pull_prefix)
        self.pump()
        self.assertFalse(any("pull before" in m for m in self.pulls()))
        after = json.loads(Path(self.key_path).read_text())
        self.assertEqual(after["key"], self.key_hex)
        self.assertNotIn("inbox", after["legacy"])
        self.assertNotIn("pull", after["legacy"])
        self.assertFalse(self.chan().has("old1"))

    def test_revoke_keeps_the_key_bytes_and_the_mode(self):
        self._legacy_then_key()
        self._truncate_and_refill(self.inbox, FORGED)
        self.pump()
        after = json.loads(Path(self.key_path).read_text())
        self.assertEqual(after["key"], self.key_hex)
        self.assertNotIn("inbox", after["legacy"])
        self.assertIn("pull", after["legacy"])
        self.assertEqual(stat.S_IMODE(os.stat(self.key_path).st_mode), 0o600)
