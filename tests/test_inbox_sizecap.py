"""SEC-INBOX-SIZECAP-01: every inbox reader rejects a line longer than inbox_sig.MAX_RECORD_BYTES before any JSON or MAC work.

Readers: the channel pump (oss_mcp.channel_pump), the pull reader and oss_inbox list (oss_mcp.pull_messages), oss_inbox by id (oss_mcp.find_message) and
the daemon's delivery check (bridged.ClaudeChannel.has/where/_ids). Fakes only: temp dirs and the synthetic key the tests make themselves; no real
Keychain, ~/.oss, network or hub."""
import contextlib, io, json, os, sys, threading, time, tracemalloc, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_inbox_hmac import Base  # noqa: E402
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402

CAP = sig.MAX_RECORD_BYTES


def events(text, name="inbox-record-rejected"):
    return [r for r in (json.loads(x) for x in text.splitlines() if x.startswith("{")) if r.get("event") == name]


class Sized(Base):
    def setUp(self):
        super().setUp()
        b.ensure_inbox_key(self.inbox)
        for t in (mock.patch.object(self.mcp, "CHANNEL_INBOX", str(self.inbox)), mock.patch.object(self.mcp, "INBOX_MODE", "pull")):
            t.start()
            self.addCleanup(t.stop)

    def record(self, mid, text):
        with mock.patch.object(b.time, "time", return_value=1700000000.5), mock.patch.object(b, "_next_seq", return_value=7):
            return self.chan()._record(mid, text, "lead")             # fixed `at` and `seq`: the line length depends on the text alone

    @staticmethod
    def dumped(rec):
        return json.dumps(rec, ensure_ascii=False)             # exactly what ClaudeChannel._append writes, minus the newline

    def sized(self, mid, size):
        """A VALID signed record whose line is exactly `size` bytes (the text is padded; the mac is over that text)."""
        base = len(self.dumped(self.record(mid, "")).encode())
        rec = self.record(mid, "x" * (size - base))
        line = self.dumped(rec)
        self.assertEqual(len(line.encode()), size)
        return rec, line

    def put(self, path, *lines):
        with open(path, "a") as fh:
            for ln in lines:
                fh.write((ln if isinstance(ln, str) else self.dumped(ln)) + "\n")

    # ---- one runner per reader: returns (delivered texts, log events of the reader)
    def via_pump(self):
        texts = self.pump(wait=1.0)
        return texts, events(self.pump_err)

    def via_pull(self):
        self.put(self.pull, *[])                                # the pull inbox is the pull reader's file
        msgs = self.pulls()
        return msgs, events(self.pull_err)

    def via_byid(self, mid):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = self.mcp.find_message(str(self.inbox), mid)
        return ([out] if out else []), events(err.getvalue())

    def via_daemon(self, mid):
        self.logs.clear()
        found = self.chan().has(mid)
        return found, [kw for ev, kw in self.logs if ev == "inbox-record-rejected"]


class ExactCap(Sized):
    def test_pump_delivers_a_valid_record_of_exactly_the_cap_intact(self):
        rec, line = self.sized("m-cap-1", CAP)
        self.put(self.inbox, line)
        texts, evs = self.via_pump()
        self.assertEqual(texts, [rec["text"]])
        self.assertEqual(evs, [])

    def test_pull_reader_delivers_a_valid_record_of_exactly_the_cap_intact(self):
        rec, line = self.sized("m-cap-2", CAP)
        self.put(self.pull, line)
        msgs, evs = self.via_pull()
        self.assertEqual(len(msgs), 1)
        self.assertIn(rec["text"], msgs[0])
        self.assertEqual(evs, [])

    def test_oss_inbox_by_id_returns_a_valid_record_of_exactly_the_cap_intact(self):
        rec, line = self.sized("m-cap-3", CAP)
        self.put(self.inbox, line)
        out, evs = self.via_byid("m-cap-3")
        self.assertEqual(len(out), 1)
        self.assertIn(rec["text"], out[0])
        self.assertEqual(evs, [])

    def test_the_daemon_delivery_check_sees_a_valid_record_of_exactly_the_cap(self):
        _, line = self.sized("m-cap-4", CAP)
        self.put(self.inbox, line)
        found, evs = self.via_daemon("m-cap-4")
        self.assertTrue(found)
        self.assertEqual(evs, [])

    def test_the_hubs_worst_case_message_with_its_whole_envelope_fits_under_the_cap(self):
        # MAX_CHARS = 16000 code points of the worst escaping (a control character is 6 bytes), names at their 128-character limit
        rec = {"id": "i" * 128, "from": "f" * 128, "to": "t" * 128, "text": "\x01" * 16000, "at": 1234567890.123456, "seq": 2 ** 53, "mac": "0" * 64,
               "reply_to": "r" * 128, "respond_by": "2026-12-20T00:00:00.000Z"}
        n = len(self.dumped(rec).encode())
        self.assertLess(n, CAP)
        self.assertLess(n + 36000 + 16384 - 1000, CAP + 1)       # plus the vision allowance and the envelope allowance the constant's derivation names
        astral = dict(rec, text="\U0001F600" * 16000)
        self.assertLess(len(self.dumped(astral).encode()), CAP)  # 4 UTF-8 bytes each with ensure_ascii=False


class OneOver(Sized):
    """The same record plus one byte is rejected, with reason size and the offset only."""

    def check_log(self, evs, offset=0):
        self.assertEqual(len(evs), 1, evs)
        ev = evs[0]
        self.assertEqual(ev["reason"], "size")
        self.assertEqual(ev["offset"], offset)
        blob = json.dumps(ev)
        for secret in ("m-over", "xxxx", "lead", "agent-a"):
            self.assertNotIn(secret, blob)                       # no text, id or sender in the reject log

    def test_pump(self):
        rec, line = self.sized("m-over-1", CAP + 1)
        self.put(self.inbox, line)
        texts, evs = self.via_pump()
        self.assertEqual(texts, [])
        self.check_log(evs)
        self.assertEqual(Path(str(self.inbox) + ".cursor").read_text().split(":")[1], str(CAP + 2), "the cursor moved past it")

    def test_pull_reader(self):
        _, line = self.sized("m-over-2", CAP + 1)
        self.put(self.pull, line)
        msgs, evs = self.via_pull()
        self.assertEqual(msgs, [])
        self.check_log(evs, offset=0)

    def test_oss_inbox_list_uses_the_same_reader(self):
        _, line = self.sized("m-over-3", CAP + 1)
        self.put(self.pull, line)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out, _ = self.mcp.inbox_tool({"mark_read": False})
        self.assertFalse(out)
        self.check_log(events(err.getvalue()))

    def test_oss_inbox_by_id(self):
        _, line = self.sized("m-over-4", CAP + 1)
        self.put(self.inbox, line)
        out, evs = self.via_byid("m-over-4")
        self.assertEqual(out, [])
        self.check_log(evs)

    def test_daemon_delivery_check(self):
        _, line = self.sized("m-over-5", CAP + 1)
        self.put(self.inbox, line)
        found, evs = self.via_daemon("m-over-5")
        self.assertFalse(found, "an oversize line never counts as delivered")
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["reason"], "size")
        self.assertEqual(set(evs[0]) - {"reason", "offset", "file"}, set())
        self.assertNotIn("m-over", json.dumps(evs[0]))

    def test_a_huge_line_is_rejected_the_same_way_and_never_parsed_or_macd(self):
        self.put(self.inbox, '{"id":"huge-1","text":"' + "a" * (3 * CAP) + '"}')
        with mock.patch.object(sig, "inbox_rec_ok", side_effect=AssertionError("mac work on an oversize line")), \
             mock.patch.object(sig, "reject_reason", side_effect=AssertionError("verification on an oversize line")):
            texts, evs = self.via_pump()
            out, evs2 = self.via_byid("huge-1")
            found, evs3 = self.via_daemon("huge-1")
        self.assertEqual((texts, out, found), ([], [], False))
        self.assertEqual([e["reason"] for e in evs + evs2 + evs3], ["size"] * 3)

    def test_json_is_never_asked_to_parse_more_than_the_cap(self):
        real = json.loads
        seen = []

        def spy(s, *a, **k):
            seen.append(len(s))
            return real(s, *a, **k)

        self.put(self.inbox, '{"id":"huge-2","text":"' + "a" * (2 * CAP) + '"}')
        self.put(self.pull, '{"id":"huge-3","text":"' + "a" * (2 * CAP) + '"}')
        with mock.patch.object(json, "loads", spy):
            self.via_pump(); self.via_pull(); self.via_byid("x"); self.via_daemon("x")   # noqa: E702
        self.assertTrue(seen)
        self.assertLessEqual(max(seen), CAP)


class Neighbours(Sized):
    def lines(self):
        _, big = self.sized("m-big", CAP + 1)
        return self.record("m-before", "before"), big, self.record("m-after", "after")

    def test_pump_delivers_the_lines_around_an_oversize_one(self):
        before, big, after = self.lines()
        self.put(self.inbox, before, big, after)
        texts, evs = self.via_pump()
        self.assertEqual(texts, ["before", "after"])
        self.assertEqual([e["reason"] for e in evs], ["size"])
        self.assertEqual(evs[0]["offset"], len(self.dumped(before)) + 1)

    def test_pull_reader_delivers_the_lines_around_an_oversize_one(self):
        before, big, after = self.lines()
        self.put(self.pull, before, big, after)
        msgs, evs = self.via_pull()
        self.assertEqual(len(msgs), 2)
        self.assertIn("before", msgs[0])
        self.assertIn("after", msgs[1])
        self.assertEqual([e["reason"] for e in evs], ["size"])

    def test_find_message_finds_the_records_on_both_sides(self):
        before, big, after = self.lines()
        self.put(self.inbox, before, big, after)
        self.assertEqual(len(self.via_byid("m-before")[0]), 1)
        self.assertEqual(len(self.via_byid("m-after")[0]), 1)

    def test_the_daemon_check_sees_the_records_on_both_sides(self):
        before, big, after = self.lines()
        self.put(self.inbox, before, big, after)
        self.assertTrue(self.via_daemon("m-before")[0])
        self.assertTrue(self.via_daemon("m-after")[0])
        self.assertFalse(self.via_daemon("m-big")[0])

    def test_a_line_still_being_written_is_left_alone_even_when_already_oversize(self):
        before, _, _ = self.lines()
        self.put(self.inbox, before)
        with open(self.inbox, "a") as fh:
            fh.write('{"id":"part","text":"' + "a" * (2 * CAP))        # no newline yet
        texts, evs = self.via_pump()
        self.assertEqual(texts, ["before"])
        self.assertEqual(evs, [], "not rejected until its newline arrives")
        with open(self.inbox, "a") as fh:
            fh.write('"}\n')
        self.put(self.inbox, self.record("m-after", "after"))
        texts, evs = self.via_pump()
        self.assertEqual(texts, ["after"])
        self.assertEqual([e["reason"] for e in evs], ["size"])


class LegacyPrefix(Base):
    """An oversize line that was in the inbox when the key was created (the legacy migration allowance) is rejected too."""

    def test_every_reader_rejects_an_oversize_legacy_line_and_keeps_the_small_ones(self):
        small = lambda i, t: json.dumps({"id": i, "text": t})                       # noqa: E731
        huge = json.dumps({"id": "legacy-huge", "text": "a" * (CAP + 10)})
        for path in (self.inbox, self.pull):
            with open(path, "w") as fh:
                fh.write("\n".join([small("old-1", "old one"), huge, small("old-2", "old two")]) + "\n")
        b.ensure_inbox_key(self.inbox, self.pull)                                   # key created now: all three lines are legacy
        doc = json.loads(Path(str(self.inbox) + ".key").read_text())
        self.assertTrue(doc["legacy"], "the legacy slots were recorded")
        with mock.patch.object(self.mcp, "CHANNEL_INBOX", str(self.inbox)), mock.patch.object(self.mcp, "INBOX_MODE", "pull"):
            texts = self.pump(wait=1.0)
            self.assertEqual(texts, ["old one", "old two"])
            self.assertEqual([e["reason"] for e in events(self.pump_err)], ["size"])
            msgs = self.pulls()
            self.assertEqual(len(msgs), 2)
            self.assertEqual([e["reason"] for e in events(self.pull_err)], ["size"])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertIsNone(self.mcp.find_message(str(self.inbox), "legacy-huge"))
                self.assertIsNotNone(self.mcp.find_message(str(self.inbox), "old-2"))
            self.assertIn("size", [e["reason"] for e in events(err.getvalue())])
        self.logs.clear()
        self.assertFalse(b.ClaudeChannel(self.inbox, agent="agent-a").has("legacy-huge"))
        self.assertTrue(b.ClaudeChannel(self.inbox, agent="agent-a").has("old-2"))
        self.assertIn("size", [kw["reason"] for ev, kw in self.logs if ev == "inbox-record-rejected"])


class IterLines(unittest.TestCase):
    def run_lines(self, data, start=0, end=None, cap=10):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f"
            p.write_bytes(data)
            with open(p, "rb") as fh:
                return list(sig.iter_lines(fh, start, len(data) if end is None else end, cap=cap, chunk=4))

    def test_offsets_lengths_and_the_oversize_marker(self):
        got = self.run_lines(b"abc\n" + b"x" * 11 + b"\nzz\n")
        self.assertEqual(got, [(0, 4, b"abc"), (4, 12, None), (16, 3, b"zz")])

    def test_a_line_of_exactly_the_cap_is_kept_and_one_more_byte_is_not(self):
        self.assertEqual(self.run_lines(b"x" * 10 + b"\n"), [(0, 11, b"x" * 10)])
        self.assertEqual(self.run_lines(b"x" * 11 + b"\n"), [(0, 12, None)])

    def test_an_unfinished_last_line_is_not_returned_and_start_end_are_honoured(self):
        self.assertEqual(self.run_lines(b"ab\ncd"), [(0, 3, b"ab")])
        self.assertEqual(self.run_lines(b"ab\ncd\nef\n", start=3), [(3, 3, b"cd"), (6, 3, b"ef")])
        self.assertEqual(self.run_lines(b"ab\ncd\nef\n", start=0, end=6), [(0, 3, b"ab"), (3, 3, b"cd")])
        self.assertEqual(self.run_lines(b""), [])
        self.assertEqual(self.run_lines(b"\n\n"), [(0, 1, b""), (1, 1, b"")])

    def test_a_sixteen_megabyte_line_costs_a_bounded_amount_of_memory(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "f"
            with open(p, "wb") as fh:
                fh.write(b"ok\n")
                fh.write(b"y" * (16 * 1024 * 1024) + b"\n")
                fh.write(b"after\n")
            # Robust under PYTHONTRACEMALLOC (TEST-SIZECAP-TRACEMALLOC-01): if tracing is already on, it is someone else's, so do not restart or stop it and do not
            # trust its global peak (it holds every earlier test's high-water mark, 56 MB seen). Measure a DELTA: reset the peak right before the measured call and
            # compare the peak with what was already traced at that moment.
            already = tracemalloc.is_tracing()
            if not already:
                tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                base, _ = tracemalloc.get_traced_memory()
                with open(p, "rb") as fh:
                    got = list(sig.iter_lines(fh, 0, p.stat().st_size))
                _, top = tracemalloc.get_traced_memory()
                peak = top - base
            finally:
                if not already:
                    tracemalloc.stop()
        self.assertEqual([(a, n, ln) for a, n, ln in got], [(0, 3, b"ok"), (3, 16 * 1024 * 1024 + 1, None), (3 + 16 * 1024 * 1024 + 1, 6, b"after")])
        self.assertLess(peak, 2 * CAP + 4 * sig.READ_CHUNK, peak)

    def test_the_constant_is_the_documented_one(self):
        self.assertEqual(CAP, 262144)
        self.assertGreater(CAP, 16000 * 6 + 4 * 1500 * 6 + 16384)       # the derivation's total fits with room to spare
        self.assertLess(CAP, 2 * (16000 * 6 + 4 * 1500 * 6 + 16384) + 1)


if __name__ == "__main__":
    unittest.main()
