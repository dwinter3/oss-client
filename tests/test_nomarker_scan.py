"""SEC-INBOX-READPATH-NOMARKER-02: with no key and no marker, a signed record (a top-level `mac`) anywhere in the inbox or pull inbox means a key existed, so every
reader (channel pump, pull reader, oss_inbox list and by id) refuses like a lost key, and so does the daemon's delivery check. Unsigned-only histories stay delivered.
The evidence scan (inbox_keyfile._carries_mac) reads the WHOLE file in linear time (up to MAC_SCAN_HARD_CAP, 256 MiB; a larger keyless, markerless file is ambiguous and
refused with its own log reason), only parses a line that contains the bytes "mac", needs a TOP-LEVEL "mac" key, and is cached per (path, inode, size, mtime).
Big files are written in a few large writes. Fakes only: temp dirs and synthetic keys."""
import json, os, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_nomarker_readpath import NoMarker, UNSIGNED, SIGNED_TEXT  # noqa: E402
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402
import inbox_keyfile as kf  # noqa: E402

MIB = 1024 * 1024
LINE = (json.dumps({"id": "old-%08d", "from": "x", "to": "agent-a", "text": "legacy " + "x" * 120, "at": 1.0, "seq": 1}) + "\n")


def legacy_prefix(path, mib):
    """Write about `mib` MiB of unsigned legacy lines."""
    block = (LINE % 0).encode() * 8192
    with open(path, "wb") as fh:
        for _ in range((mib * MIB) // len(block) + 1):
            fh.write(block)


class Scan(NoMarker):
    def signed_line(self):
        b.ensure_inbox_key(self.inbox)
        rec = self.chan()._record("s-late", SIGNED_TEXT, "lead")
        return (json.dumps(rec) + "\n").encode()

    def big_signed_history(self, mib, which="inbox"):
        line = self.signed_line()
        target = self.inbox if which == "inbox" else self.pull
        legacy_prefix(target, mib)
        with open(target, "ab") as fh:
            fh.write(line)
        self.lose_key_and_markers()

    def refuses_everywhere(self):
        texts, stopped = self.r_pump()
        self.assertEqual((texts, stopped), ([], True))
        self.assertTrue(self.r_pull()[1])
        self.assertTrue(self.r_byid("s-late")[1])
        self.assertEqual(self.r_daemon("s-late"), (False, True))
        self.assertEqual(self.r_daemon("old-00000000"), (False, True))

    # ---- the scan itself
    def test_a_signed_record_after_a_17_mib_legacy_prefix_is_found_and_every_reader_and_the_daemon_refuse(self):
        self.big_signed_history(17)                        # the old 16 MiB head-only scan stopped before this line
        self.assertGreater(self.inbox.stat().st_size, 17 * MIB)
        self.assertTrue(kf._carries_mac(self.inbox))
        self.refuses_everywhere()

    def test_a_signed_record_after_a_34_mib_prefix_is_found_by_the_tail_window(self):
        self.big_signed_history(34)                        # beyond head + tail windows only the tail can see it
        self.assertTrue(kf._carries_mac(self.inbox))
        self.refuses_everywhere()

    def test_a_signed_line_in_the_middle_of_a_40_mib_inbox_is_found_and_everything_refuses(self):
        # QA's evasion of the old head+tail windows: 20 MiB legacy, one signed line, 20 MiB more unsigned. The whole file is scanned now.
        line = self.signed_line()
        legacy_prefix(self.inbox, 20)
        with open(self.inbox, "ab") as fh:
            fh.write(line)
        with open(self.inbox, "ab") as fh:
            block = (LINE % 0).encode() * 8192
            for _ in range((20 * MIB) // len(block) + 1):
                fh.write(block)
        self.lose_key_and_markers()
        self.assertGreater(self.inbox.stat().st_size, 40 * MIB)
        self.assertTrue(kf._carries_mac(self.inbox))
        self.refuses_everywhere_but_old(self.inbox)

    def refuses_everywhere_but_old(self, _path):
        texts, stopped = self.r_pump()
        self.assertEqual((texts, stopped), ([], True))
        self.assertTrue(self.r_pull()[1])
        self.assertTrue(self.r_byid("s-late")[1])
        self.assertEqual(self.r_daemon("s-late"), (False, True))

    def test_a_file_over_the_hard_cap_cannot_be_checked_so_it_is_ambiguous_and_refused_with_its_own_log_reason(self):
        with open(self.inbox, "wb") as fh:
            fh.truncate(kf.MAC_SCAN_HARD_CAP)                     # sparse: exactly at the cap is still scanned (it holds no line)
            fh.seek(0, 2)
        self.assertFalse(kf._carries_mac(self.inbox))
        with open(self.inbox, "ab") as fh:
            fh.write((json.dumps(UNSIGNED) + "\n").encode())      # one unsigned line more: now over the cap
        self.assertGreater(self.inbox.stat().st_size, kf.MAC_SCAN_HARD_CAP)
        events = []
        with mock.patch.object(sig, "on_event", lambda ev, **kw: events.append((ev, kw))), mock.patch.object(kf, "_scan_mac", side_effect=AssertionError("not read")):
            self.assertTrue(kf._carries_mac(self.inbox))
            self.assertTrue(kf._carries_mac(self.inbox))          # cached: one event
        self.assertEqual([(e, kw["reason"]) for e, kw in events], [("inbox-key-scan-refused", "too-large")])
        self.assertNotIn("text", json.dumps(events))
        with self.assertRaises(sig.InboxKeyLost):
            self.mcp.Verifier.load(str(self.inbox), "inbox")
        self.assertEqual(self.r_daemon("u-1"), (False, True))

    def test_the_scan_looks_at_every_line_once(self):
        with open(self.inbox, "wb") as fh:
            fh.write((b'{"id":"a","text":"x"}\n') * (2 * MIB // 22))
        lines = self.inbox.stat().st_size // 22
        with mock.patch.object(kf, "_line_has_mac", wraps=kf._line_has_mac) as probe:
            self.assertFalse(kf._scan_mac(str(self.inbox)))
        self.assertEqual(probe.call_count, lines, "one look per line, none repeated, none skipped")

    def test_the_scan_is_linear_20_mib_of_short_lines_is_one_pass(self):
        # QA measured 7.9 s for 20 MiB of short lines when the chunk was re-sliced on every line (about 0.2 s linear). The bound is generous for a loaded CI box
        # and still far under the quadratic cost.
        with open(self.inbox, "wb") as fh:
            fh.write((b'{"id":"a","text":"x"}\n') * (20 * MIB // 22))
        import time as _t, tracemalloc
        t0 = _t.monotonic()
        self.assertFalse(kf._scan_mac(str(self.inbox)))
        took = _t.monotonic() - t0
        if tracemalloc.is_tracing():
            return          # TEST-SIZECAP-TRACEMALLOC-01: tracing slows every allocation about 10x, so a wall-clock bound means nothing; the deterministic one-look-per-line test still runs
        self.assertLess(took, 2.5, f"took {took:.2f} s")

    def test_a_signed_record_on_the_last_line_without_a_trailing_newline_is_found(self):
        line = self.signed_line().rstrip(b"\n")
        with open(self.inbox, "wb") as fh:
            fh.write((LINE % 0).encode() * 50 + line)
        self.assertFalse(self.inbox.read_bytes().endswith(b"\n"))
        self.assertTrue(kf._scan_mac(str(self.inbox)))          # mutation "ignore the final carry" returns False here
        self.lose_key_and_markers()
        self.assertTrue(kf._carries_mac(self.inbox))

    def test_an_oversize_line_across_a_chunk_boundary_is_dropped_whole_its_tail_is_not_a_line(self):
        # chunk 1 ends exactly where the oversize line's tail begins, and the tail is itself a valid object with a top-level "mac": if the scan did not
        # keep dropping the oversize line after the boundary, it would parse that tail as a line and call it evidence.
        filler = b'{"id":"f"}\n' * ((kf._MAC_CHUNK - 300000) // 11)
        head = b"x" * (kf._MAC_CHUNK - len(filler))
        self.assertGreater(len(head), kf._MAC_LINE_MAX)
        tail = b'{"mac": "z"}'
        with open(self.inbox, "wb") as fh:
            fh.write(filler + head + tail + b"\n" + (LINE % 1).encode() * 10)
        self.assertEqual(self.inbox.read_bytes().index(tail), kf._MAC_CHUNK, "the tail starts exactly at the chunk boundary")
        self.assertFalse(kf._scan_mac(str(self.inbox)))
        # the same file with the oversize line made short enough is evidence (the control: the tail text really would count)
        with open(self.inbox, "wb") as fh:
            fh.write(b'{"id":"f"}\n' + tail + b"\n")
        self.assertTrue(kf._scan_mac(str(self.inbox)))

    def test_inbox_keyfile_imported_alone_checks_an_over_cap_file_without_an_event_hook(self):
        import subprocess
        big = self.inbox.parent / "alone.jsonl"
        with open(big, "wb") as fh:
            fh.truncate(kf.MAC_SCAN_HARD_CAP + 1)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import inbox_keyfile as kf; assert not hasattr(kf, '_owner'); "
                "print(kf._carries_mac(sys.argv[2]))")
        r = subprocess.run([sys.executable, "-I", "-c", code, str(Path(kf.__file__).parent), str(big)], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "True"), r.stderr)

    def test_a_mac_in_the_pull_inbox_only_is_enough(self):
        self.big_signed_history(1, which="pull")
        legacy_prefix(self.inbox, 1)                       # the main inbox is plain unsigned
        self.assertFalse(kf._carries_mac(self.inbox))
        self.assertTrue(kf._carries_mac(self.pull))
        self.assertTrue(self.r_pull()[1])
        self.assertTrue(self.r_pump()[1])

    def test_a_large_unsigned_only_inbox_is_still_delivered_and_a_message_mentioning_mac_is_not_evidence(self):
        legacy_prefix(self.inbox, 20)
        with open(self.inbox, "ab") as fh:
            fh.write((json.dumps({"id": "t-1", "from": "x", "to": "agent-a", "text": 'the "mac" field and a mac address', "at": 1.0, "seq": 2}) + "\n").encode())
            fh.write((json.dumps({"id": "t-2", "text": "nested", "extra": {"mac": "0" * 64}}) + "\n").encode())
        self.assertFalse(kf._carries_mac(self.inbox))
        self.assertIsNone(self.mcp.Verifier.load(str(self.inbox), "inbox"))      # legacy: no key, no refusal
        self.assertEqual(self.chan().where("t-1"), "channel")
        self.assertEqual(self.r_daemon("t-2")[1], False)

    def test_a_line_over_the_record_cap_is_not_parsed_and_the_scan_goes_on(self):
        huge = b'{"id": "h", "mac": "' + b"0" * (kf._MAC_LINE_MAX + 10) + b'"}\n'
        self.inbox.write_bytes(huge + (LINE % 1).encode())
        self.assertFalse(kf._carries_mac(self.inbox))
        self.inbox.write_bytes(huge + self.signed_line())
        self.assertTrue(kf._carries_mac(self.inbox))
        self.assertEqual(kf._MAC_LINE_MAX, sig.MAX_RECORD_BYTES)

    # ---- the cache
    def test_the_scan_is_cached_per_path_inode_size_and_mtime(self):
        self.big_signed_history(1)
        kf._MAC_CACHE.clear()
        with mock.patch.object(kf, "_scan_mac", wraps=kf._scan_mac) as scan:
            for _ in range(5):
                self.assertTrue(kf._carries_mac(self.inbox))
            self.assertEqual(scan.call_count, 1, "five checks of an unchanged file scan it once")
            for _ in range(5):
                self.r_daemon("s-late")                       # has() looks at both files, repeatedly
            self.assertEqual(scan.call_count, 1, "the daemon's has() hits the cached inbox answer (the pull inbox is not even needed)")
            with open(self.inbox, "ab") as fh:
                fh.write((LINE % 2).encode())                 # the file changed: it is scanned again
            self.assertTrue(kf._carries_mac(self.inbox))
            self.assertEqual(scan.call_count, 2)

    def test_the_pumps_poll_does_not_rescan_an_unchanged_inbox(self):
        self.big_signed_history(1)
        kf._MAC_CACHE.clear()
        with mock.patch.object(kf, "_scan_mac", wraps=kf._scan_mac) as scan:
            for _ in range(20):
                with self.assertRaises(sig.InboxKeyLost):
                    self.mcp.Verifier.load(str(self.inbox), "inbox")
            self.assertLessEqual(scan.call_count, 2)          # inbox once, pull inbox once

    # ---- QA's three gaps from #125
    def test_gap_a_mac_only_in_the_pull_inbox_the_daemon_refuses(self):
        b.ensure_inbox_key(self.inbox)
        line = (json.dumps(self.chan()._record("p-1", "p", "lead")) + "\n")
        self.pull.write_text(line)
        self.inbox.write_text(json.dumps(UNSIGNED) + "\n")
        self.lose_key_and_markers()
        self.assertFalse(kf._carries_mac(self.inbox))
        self.logs.clear()
        self.assertFalse(self.chan(signed=False).has("u-1"))
        self.assertTrue(any(ev == "inbox-key-unusable" for ev, _ in self.logs))

    def test_gap_b_mac_only_in_the_main_inbox_the_daemon_refuses(self):
        b.ensure_inbox_key(self.inbox)
        self.inbox.write_text(json.dumps(self.chan()._record("m-1", "m", "lead")) + "\n")
        self.pull.write_text(json.dumps(UNSIGNED) + "\n")
        self.lose_key_and_markers()
        self.assertFalse(kf._carries_mac(self.pull))
        self.assertFalse(self.chan(signed=False).has("u-1"))
        self.assertFalse(self.chan(signed=False).has("m-1"))

    def test_gap_c_a_daemon_built_from_a_drop_in_spec_with_inbox_signed_refuses_with_no_key(self):
        from test_bridged import FakeSqs, NOW
        from test_peer_bind import FakeMailbox
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        legacy = {"id": "m-real", "from": "x", "to": "agent-a", "text": "FORGED", "at": 1.0, "seq": 1}
        self.inbox.write_text(json.dumps(legacy) + "\n")           # a keyless, markerless inbox with only unsigned lines
        (tmp / "agents.d").mkdir()
        (tmp / "bridged.json").write_text(json.dumps({"agents": {}}))
        (tmp / "agents.d" / "agent-a.json").write_text(json.dumps(
            {"adapter": "claude", "inbox": str(self.inbox), "agent": "agent-a", "inbox_signed": True}))
        specs, _dropins = b.load_agents(str(tmp / "bridged.json"))
        self.assertTrue(specs["agent-a"]["inbox_signed"])
        sqs = FakeSqs()
        ledger = b.Ledger(tmp / "l.db")
        self.addCleanup(ledger.close)
        d = b.Daemon(sqs, FakeMailbox(sqs), ledger, {"ag_a0000000000001": b.build_adapter(specs["agent-a"])}, "acme", now=lambda: NOW,
                     names={"ag_a0000000000001": "agent-a"})
        self.addCleanup(d.close)
        adapter = d.adapters["ag_a0000000000001"]
        self.assertTrue(adapter.signed)
        self.assertFalse(adapter.has("m-real"), "signed by the drop-in spec: even an unsigned-only keyless inbox counts nothing")
        with self.assertRaises(sig.InboxKeyError):
            adapter.inject("the real message", "m-real", "lead")
        legacy_spec = dict(specs["agent-a"], inbox_signed=False)
        self.assertTrue(b.build_adapter(legacy_spec).has("m-real"), "and the same inbox for a legacy unsigned spec is unchanged")


if __name__ == "__main__":
    unittest.main()
