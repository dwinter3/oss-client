"""SEC-INBOX-KEY-MIGRATE-02: a two-item legacy slot [inode, size] is upgraded in place, by the key's owner, to [inode, size, digest] at the first
look. The same behaviour as the hosted service's legacy_upgrade; upgraded_key.template holds the key file bytes that code produced for legacy.ndjson,
vendored here as bytes (not as code)."""
import json
import os
import stat
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_hmac import Base  # noqa: E402
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "inbox_hmac"
LEGACY = (FIX / "legacy.ndjson").read_bytes()
SIZE = len(LEGACY)
DIGEST = "21304da1540f1e6aea4d468dd9a00f161d9cb8d709e196d60c3a6bb5bb4631ad"
KEYHEX = bytes(range(32)).hex()


class Migrate(Base):
    def setUp(self):
        super().setUp()
        self.events = []
        patch = mock.patch.object(sig, "on_event", lambda event, **kw: self.events.append((event, kw)))
        patch.start()
        self.addCleanup(patch.stop)
        self.keyp = Path(b.inbox_key_path(self.inbox))

    def install(self, slot=None, extra=None):
        self.inbox.write_bytes(LEGACY)
        ino = self.inbox.stat().st_ino
        legacy = {"inbox": [ino, SIZE] if slot is None else slot}
        legacy.update(extra or {})
        self.keyp.write_text(json.dumps({"v": 1, "key": KEYHEX, "created": 1.0, "legacy": legacy}))
        self.keyp.chmod(0o600)
        return ino

    def doc(self):
        return json.loads(self.keyp.read_text())

    def has_ids(self):
        ch = self.chan()
        return {i for i in ("old1", "old2", "f") if ch.has(i)}

    def pump_ids(self):
        return {json.loads(t)["id"] if t.startswith("{") else t for t in self.pump(wait=0.4)}

    def readers(self):
        return {"has": self.has_ids, "pump": lambda: {t for t in self.pump(wait=0.4)}}

    def ups(self):
        return [kw for ev, kw in self.events if ev == "inbox-key-legacy-upgraded"]

    def test_the_upgraded_key_file_is_byte_identical_to_agent_bridges(self):
        ino = self.install()
        legacy = {"inbox": [ino, SIZE]}
        sig.upgrade_legacy(str(self.keyp), legacy, "inbox", str(self.inbox))
        want = (FIX / "upgraded_key.template").read_text().replace("{ino}", str(ino))
        self.assertEqual(self.keyp.read_text(), want)
        self.assertEqual(legacy["inbox"], [ino, SIZE, DIGEST])
        self.assertEqual(self.keyp.stat().st_mode & 0o777, 0o600)

    def test_a_two_item_slot_is_upgraded_once_by_every_reader_and_then_locked(self):
        for name, run in self.readers().items():
            with self.subTest(reader=name):
                self.events.clear()
                ino = self.install()
                run()
                self.assertEqual(self.doc()["legacy"]["inbox"], [ino, SIZE, DIGEST], name)
                self.assertEqual(self.doc()["key"], KEYHEX)
                mtime = self.keyp.stat().st_mtime_ns
                run()
                self.assertEqual(self.keyp.stat().st_mtime_ns, mtime, "no second rewrite")
                self.assertEqual(self.ups(), [{"role": "inbox"}], "one log line")
                forged = bytearray(LEGACY)
                forged[10:14] = b"EVIL"
                self.inbox.write_bytes(bytes(forged))                 # same length, same inode
                self.assertEqual(self.reject_why(), "unsigned", name)
                self.assertEqual(self.doc()["legacy"]["inbox"], [ino, SIZE, DIGEST])

    def reject_why(self):
        ver = self.mcp.Verifier.load(str(self.inbox), "inbox")
        st = self.inbox.stat()
        return ver.reject_reason({"id": "old1", "text": "x"}, st.st_ino, SIZE, self.inbox, st.st_size)

    def test_the_genuine_old_records_still_flow_after_the_upgrade(self):
        self.install()
        got = self.pump(wait=0.4)
        self.assertEqual(len(got), 2, got)
        self.assertIn("inbox", self.doc()["legacy"])

    def test_a_shrink_before_the_first_look_revokes_instead_of_upgrading(self):
        for name, run in self.readers().items():
            with self.subTest(reader=name):
                self.events.clear()
                self.install()
                with open(self.inbox, "r+b") as fh:
                    fh.truncate(20)
                run()
                self.assertNotIn("inbox", self.doc()["legacy"], name)
                self.assertEqual(self.ups(), [])

    def test_a_new_inode_before_the_first_look_revokes_instead_of_upgrading(self):
        for name, run in self.readers().items():
            with self.subTest(reader=name):
                self.events.clear()
                self.install()
                side = self.d / "a" / "side"
                side.write_bytes(LEGACY)
                os.replace(side, self.inbox)
                run()
                self.assertNotIn("inbox", self.doc()["legacy"], name)
                self.assertEqual(self.ups(), [])

    def test_a_non_owner_leaves_the_file_byte_identical(self):
        ino = self.install()
        before = self.keyp.read_bytes()
        with mock.patch.object(sig, "_edit", lambda k, fn: False):
            legacy = {"inbox": [ino, SIZE]}
            sig.upgrade_legacy(str(self.keyp), legacy, "inbox", str(self.inbox))
            self.assertEqual(legacy["inbox"], [ino, SIZE])
            self.has_ids()
            self.pump(wait=0.3)
        self.assertEqual(self.keyp.read_bytes(), before)
        self.assertEqual(self.ups(), [])

    def test_a_loose_or_linked_key_is_never_rewritten(self):
        ino = self.install()
        self.keyp.chmod(0o644)
        before = self.keyp.read_bytes()
        legacy = {"inbox": [ino, SIZE]}
        sig.upgrade_legacy(str(self.keyp), legacy, "inbox", str(self.inbox))
        sig.drop_legacy(str(self.keyp), "inbox")
        self.assertEqual(self.keyp.read_bytes(), before)
        self.keyp.chmod(0o600)
        link = self.d / "a" / "l.key"
        link.symlink_to(self.keyp)
        sig.upgrade_legacy(str(link), legacy, "inbox", str(self.inbox))
        sig.drop_legacy(str(link), "inbox")
        self.assertEqual(self.keyp.read_bytes(), before)
        self.assertEqual(len(legacy["inbox"]), 2)

    def test_upgrade_itself_refuses_a_shrunk_or_replaced_file(self):
        """Called directly (a reader that skipped observe, or a file that changed between observe and the locked read)."""
        ino = self.install()
        before = self.keyp.read_bytes()
        with open(self.inbox, "r+b") as fh:
            fh.truncate(SIZE - 1)
        legacy = {"inbox": [ino, SIZE]}
        sig.upgrade_legacy(str(self.keyp), legacy, "inbox", str(self.inbox))
        self.assertEqual(self.keyp.read_bytes(), before)
        self.assertEqual(legacy["inbox"], [ino, SIZE])
        self.inbox.write_bytes(LEGACY)
        side = self.d / "a" / "side"
        side.write_bytes(LEGACY)
        os.replace(side, self.inbox)                             # same bytes, another inode
        sig.upgrade_legacy(str(self.keyp), legacy, "inbox", str(self.inbox))
        self.assertEqual(self.keyp.read_bytes(), before)
        self.assertEqual(self.ups(), [])

    def test_a_three_item_slot_is_untouched(self):
        ino = self.install(slot=None)
        self.keyp.write_text(json.dumps({"v": 1, "key": KEYHEX, "created": 1.0, "legacy": {"inbox": [ino, SIZE, DIGEST]}}))
        self.keyp.chmod(0o600)
        before, mtime = self.keyp.read_bytes(), self.keyp.stat().st_mtime_ns
        self.has_ids()
        self.pump(wait=0.3)
        self.assertEqual(self.keyp.read_bytes(), before)
        self.assertEqual(self.keyp.stat().st_mtime_ns, mtime)

    def test_concurrent_upgrade_leaves_one_valid_key_upgraded_once(self):
        for trial in range(20):
            self.events.clear()
            ino = self.install(extra={"pull": [7, 5, DIGEST]})
            gate = threading.Barrier(4)
            ends = []

            def go():
                legacy = {"inbox": [ino, SIZE]}
                gate.wait()
                sig.upgrade_legacy(str(self.keyp), legacy, "inbox", str(self.inbox))
                ends.append(legacy["inbox"])
            ts = [threading.Thread(target=go) for _ in range(4)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            doc = self.doc()
            self.assertEqual(doc["legacy"], {"inbox": [ino, SIZE, DIGEST], "pull": [7, 5, DIGEST]}, trial)
            self.assertEqual(doc["key"], KEYHEX)
            self.assertTrue(all(e == doc["legacy"]["inbox"] for e in ends), ends)
            self.assertEqual(len(self.ups()), 1, "one log line, from the process that rewrote")
            self.assertEqual([p.name for p in self.keyp.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_concurrent_revoke_and_upgrade_of_two_roles_keep_the_other(self):
        for trial in range(20):
            ino = self.install(extra={"pull": [7, 5, DIGEST]})
            gate = threading.Barrier(3)

            def up():
                gate.wait()
                sig.upgrade_legacy(str(self.keyp), {"inbox": [ino, SIZE]}, "inbox", str(self.inbox))

            def drop(role):
                gate.wait()
                sig.drop_legacy(str(self.keyp), role)
            ts = [threading.Thread(target=up), threading.Thread(target=drop, args=("pull",)), threading.Thread(target=drop, args=("pull",))]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(self.doc()["legacy"], {"inbox": [ino, SIZE, DIGEST]}, trial)

    def test_drop_rechecks_the_inode_after_the_lock(self):
        """The key file replaced while a dropper waits for the lock: it must edit the new file, not a stale one (drop_legacy lacked this)."""
        self.install(extra={"pull": [7, 5, DIGEST]})
        real = os.lstat
        swapped = []

        def lstat(path, *a, **k):
            r = real(path, *a, **k)
            if str(path) == str(self.keyp) and not swapped and len(swapped) == 0 and getattr(lstat, "armed", False):
                swapped.append(1)
                side = str(self.keyp) + ".swap"
                Path(side).write_text(json.dumps({"v": 1, "key": KEYHEX, "created": 1.0, "legacy": {"pull": [7, 5, DIGEST], "inbox": [1, 2, "d"]}}))
                os.chmod(side, 0o600)
                os.replace(side, self.keyp)
            return r
        lstat.armed = False
        calls = []

        def counting(path, *a, **k):
            if str(path) == str(self.keyp):
                calls.append(1)
                lstat.armed = len(calls) == 1          # swap just after the first lstat (the permission check), before the locked re-check
            return lstat(path, *a, **k)
        with mock.patch.object(sig.os, "lstat", counting):
            sig.drop_legacy(str(self.keyp), "pull")
        self.assertEqual(self.doc()["legacy"], {"inbox": [1, 2, "d"]}, "the replacement file was edited, so its other role survives and pull is gone")


if __name__ == "__main__":
    unittest.main()
