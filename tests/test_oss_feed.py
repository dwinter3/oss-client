import json
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss" / "viewers"))
import oss_feed as f  # noqa: E402

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def plain(s):
    return ANSI.sub("", s)


class Formatting(unittest.TestCase):
    def test_latency(self):
        self.assertEqual([f.latency(x) for x in (None, -1, 0.44, 12.7, 185, 7800, 200000)],
                         ["-", "-", "0.4s", "12s", "3m05s", "2h10m", "2d"])

    def test_parse_ts(self):
        self.assertEqual(f.parse_ts("2026-12-17T12:45:11.360Z"), 1797511511.36)
        self.assertEqual(f.parse_ts("2026-12-17T12:45:11+00:00"), 1797511511.0)
        self.assertIsNone(f.parse_ts("nope"))
        self.assertIsNone(f.parse_ts(None))
        self.assertEqual(f.parse_ts(5), 5.0)

    def test_state_mapping(self):
        for s in ("queued", "delivered", "replied", "rejected", "expired"):
            self.assertEqual(f.state_of(s, "done"), s)
        self.assertEqual(f.state_of("weird", "done"), "unknown")
        self.assertEqual([f.state_of(None, x) for x in ("held", "failed", "injected", "done", "dropped", "zzz")],
                         ["queued", "queued", "delivered", "delivered", "rejected", "unknown"])
        self.assertEqual(f.STATE_COLOUR["queued"], f.YELLOW)
        self.assertEqual(f.STATE_COLOUR["replied"], f.GREEN)
        self.assertEqual(f.STATE_COLOUR["rejected"], f.RED)
        self.assertEqual(f.STATE_COLOUR["expired"], f.RED)

    def test_subject_is_one_clean_line_cut_to_sixty(self):
        self.assertEqual(f.subject_of("\n \nhello\nworld"), "hello")
        self.assertEqual(f.subject_of(""), "(empty)")
        s = f.subject_of("x" * 100)
        self.assertEqual((len(s), s[-1]), (60, "…"))
        self.assertNotIn("\x1b", f.subject_of("a\x1b[2Jb\rc"))

    def test_fit_pads_and_cuts_by_cells(self):
        self.assertEqual(f.fit("ab", 5), "ab   ")
        self.assertEqual(f.fit("abcdefgh", 5), "abcd…")
        self.assertEqual(f.cells(f.fit("日本語日本語", 7)), 7)

    def test_row_line_width_and_tiers(self):
        r = {"ts": 1797511511.0, "sender": "oss-lead", "recipient": "bt-oss-claude", "state": "replied",
             "delivery_s": 0.5, "reply_s": 19, "subject": "Observer UX test " * 5, "children": []}
        for w in (120, 100, 90, 80, 70, 60, 50, 40, 30):
            line = plain(f.row_line(r, w))
            self.assertEqual(f.cells(line), w, w)
        full = plain(f.row_line(r, 100))
        self.assertIn("oss-lead → bt-oss-claude", full)
        self.assertIn("0.5s", full)
        self.assertIn("19s", full)
        self.assertNotIn("oss-lead →", plain(f.row_line(r, 70)))   # narrow tier drops the sender
        child = plain(f.row_line({**r, "sender": "bt-oss-claude", "recipient": "oss-lead"}, 100, indent=True))
        self.assertIn("↳ bt-oss-claude → oss-lead", child)

    def test_colour_follows_state(self):
        r = {"ts": 1.0, "sender": "a", "recipient": "b", "state": "queued", "subject": "s", "children": []}
        self.assertIn("38;5;220m", f.row_line(r, 100))
        self.assertIn("38;5;203m", f.row_line({**r, "state": "rejected"}, 100))
        self.assertNotIn("\x1b", f.row_line(r, 100, color=False))

    def test_header_counts(self):
        h = plain("\n".join(f.header_lines([("a", True), ("b", False), ("c", True)], 80, now=0)))
        self.assertIn("2 online", h)
        self.assertIn("1 offline", h)
        self.assertIn("offline: b", h)
        self.assertIn("all agents online", plain("\n".join(f.header_lines([("a", True)], 80))))


class Rows(unittest.TestCase):
    def ledger(self):
        return {"deliveries": [("m1", "ag1", "done", 1000.0), ("p1", "ag1", "done", 900.0), ("m2", "ag2", "held", 1100.0)],
                "replies": [("m1", "WOKE 42\nmore", "pushed", 1000.5)], "names": {"ag1": "bt-a", "ag2": "bt-b"}}

    def test_threading_latency_and_states(self):
        hub = {"m1": {"from": "oss-lead", "to": "bt-a", "state": "delivered", "sent_at": "1970-01-01T00:16:38Z",
                      "delivered_at": "1970-01-01T00:16:39Z", "message": "ping\nbody"},
               "p1": {"_absent": True, "state": "absent"}}
        rows = f.build_rows(self.ledger(), hub)
        by = {r["id"]: r for r in rows}
        self.assertEqual([r["id"] for r in rows], ["m2", "m1", "p1"])      # newest first
        m1 = by["m1"]
        self.assertEqual((m1["sender"], m1["recipient"], m1["subject"]), ("oss-lead", "bt-a", "ping"))
        self.assertEqual(m1["state"], "replied")                           # a local reply upgrades 'delivered'
        self.assertEqual(m1["delivery_s"], 1.0)
        self.assertEqual(m1["reply_s"], 1.5)
        child = m1["children"][0]
        self.assertEqual((child["sender"], child["recipient"], child["subject"]), ("bt-a", "oss-lead", "WOKE 42"))
        self.assertEqual(by["p1"]["sender"], "peer")
        # peer mail known to the ledger shows its real sender and subject
        led = self.ledger()
        led["peers"] = {"p1": ("bt-x", json.dumps({"from_session": "bt-oss-grok", "message": "lane l5 done\nmore"}), 800.0)}
        p1 = {r["id"]: r for r in f.build_rows(led, {"p1": {"_absent": True, "state": "absent"}})}["p1"]
        self.assertEqual((p1["sender"], p1["subject"]), ("peer bt-oss-grok", "lane l5 done"))
        # an unverified sender is called out
        uv = {r["id"]: r for r in f.build_rows(self.ledger(), {"m1": {"from": "x", "from_verified": False}})}["m1"]
        self.assertEqual(uv["sender"], "unverified x")
        self.assertEqual(by["p1"]["subject"], "(other sender's mail: body not visible)")
        self.assertEqual(by["m2"]["state"], "queued")                      # ledger fallback: held -> queued
        self.assertEqual(by["m2"]["recipient"], "bt-b")

    def test_frame_nests_and_truncates(self):
        rows = f.build_rows(self.ledger(), {})
        lines = f.frame(rows, [("bt-a", True)], 100, 7, color=False)
        self.assertEqual(len(lines), 7)
        self.assertTrue(all(f.cells(x) <= 100 for x in lines))
        self.assertIn("more", lines[-1])


class ReadOnly(unittest.TestCase):
    def test_ledger_reader_cannot_write(self):
        d = tempfile.mkdtemp()
        p = Path(d) / "l.db"
        db = sqlite3.connect(p)
        db.executescript("""CREATE TABLE deliveries (id TEXT, agent_id TEXT, state TEXT, attempts INT, adapter TEXT, updated REAL);
            CREATE TABLE replies (in_reply_to TEXT, message TEXT, state TEXT, created REAL);
            CREATE TABLE agents (name TEXT, agent_id TEXT);
            CREATE TABLE peer_out (id TEXT, body TEXT, from_name TEXT, created REAL);
            INSERT INTO peer_out VALUES ('m1','hello\nx','bt-p',7.0);
            INSERT INTO deliveries VALUES ('m1','ag1','done',1,'claude',5.0);
            INSERT INTO agents VALUES ('bt-a','ag1');""")
        db.commit()
        db.close()
        got = f.read_ledger(p)
        self.assertEqual(got["deliveries"], [("m1", "ag1", "done", 5.0)])
        self.assertEqual(got["names"], {"ag1": "bt-a"})
        self.assertEqual(got["peers"], {"m1": ("bt-p", "hello\nx", 7.0)})
        uri = p.resolve().as_uri() + "?mode=ro"
        ro = sqlite3.connect(uri, uri=True)
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("INSERT INTO agents VALUES ('x','y')")
        ro.close()

    def test_hub_client_is_get_only(self):
        import inspect
        src = inspect.getsource(f)
        self.assertNotIn('"POST"', src)
        self.assertNotIn('"PUT"', src)
        self.assertNotIn('"DELETE"', src)
        self.assertEqual(src.count('method="GET"'), 1)



class Polling(unittest.TestCase):
    def test_settled_and_stale_messages_are_not_refetched(self):
        h = f.Hub("http://x.invalid", "k")
        calls = []
        h._get = lambda path: calls.append(path) or {"state": "delivered"}
        h.message("a", 100.0)
        h.message("a", 101.0)                    # inside the TTL: cached
        h.message("a", 120.0, recent=False)      # stale: never polled again
        self.assertEqual(len(calls), 1)
        h.message("a", 120.0)                    # non-terminal and recent: re-read
        self.assertEqual(len(calls), 2)
        h.msgs["b"] = {"state": "replied"}
        h.message("b", 500.0)
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
