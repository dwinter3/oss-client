"""OC-INBOX-REJECT-LOG-01 and OC-INBOX-KEYLOG-RATE-01 (oss/oss_mcp.py).

1. oss_inbox with an id logs a rejected record exactly like the list path (same event, level, component and fields) and still answers "no message", so the
   caller learns nothing about the rejection.
2. The channel pump logs inbox-key-unusable at most once per 60 s per inbox (injectable clock), the next line carries `suppressed`, a changed text logs at
   once and a recovery resets it.
Fakes only: temp dirs and a synthetic key; no real key, ~/.oss, Keychain or network."""
import time
import contextlib, io, json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_inbox_hmac import Base  # noqa: E402
import bridged as b  # noqa: E402

KEYDOC = {"v": 1, "key": bytes(range(100, 132)).hex(), "created": 0, "legacy": {}}


def events(text, name="inbox-record-rejected"):
    return [r for r in (json.loads(x) for x in text.splitlines() if x.startswith("{")) if r.get("event") == name]


class RejectLog(Base):
    def setUp(self):
        super().setUp()
        b.ensure_inbox_key(self.inbox)
        for t in (mock.patch.object(self.mcp, "CHANNEL_INBOX", str(self.inbox)), mock.patch.object(self.mcp, "INBOX_MODE", "pull")):
            t.start()
            self.addCleanup(t.stop)

    def call(self, args):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = self.mcp.inbox_tool(args)
        return out, err.getvalue()

    def forge(self, rid="forged1"):
        self.append(self.pull, {"id": rid, "from": "x", "to": "agent-a", "text": "fake", "at": 1.0, "seq": 1})

    def test_a_forged_record_looked_up_by_id_is_logged_once_and_the_answer_is_not_found(self):
        self.forge()
        (res, msg), err = self.call({"id": "forged1"})
        self.assertEqual(len(events(err)), 1, err)
        ev = events(err)[0]
        self.assertEqual((ev["level"], ev["component"], ev["error_code"], ev["reason"]), ("WARN", "oss-mcp", "W_INBOX_RECORD_REJECTED", "unsigned"))
        (res2, msg2), err2 = self.call({"id": "nothere1"})
        self.assertEqual(len(events(err2)), 1)   # a lookup reads the whole file, so it meets the forged line whatever id it wants
        self.assertEqual((res, msg.replace("forged1", "X")), (res2, msg2.replace("nothere1", "X")))   # same answer as an id that does not exist
        self.assertTrue(res)
        self.assertNotIn("reject", msg.lower())
        for text in (err,):
            self.assertNotIn("fake", text)
            self.assertNotIn("forged1", text)

    def test_the_logged_line_has_the_same_fields_as_the_list_path(self):
        self.forge()
        _, err_id = self.call({"id": "forged1"})
        _, err_list = self.call({"mark_read": False})
        a, c = events(err_id)[0], events(err_list)[0]
        self.assertEqual(sorted(a), sorted(c))
        self.assertEqual({k: a[k] for k in a if k != "t"}, {k: c[k] for k in c if k != "t"})

    def test_a_valid_record_is_found_and_not_logged(self):
        self.chan().inject("hello there", "m1", "lead")
        (res, msg), err = self.call({"id": "m1"})
        self.assertFalse(res)
        self.assertIn("hello there", msg)
        self.assertEqual(events(err), [])


class Clock:
    def __init__(self):
        self.t = 0.0


class KeyLogRate(Base):
    def run_pump(self, steps, total):
        """Run channel_pump with a fake clock that advances 1 s per sleep; steps = {sleep number: callable}. Returns the inbox-key-unusable lines."""
        clock, n = Clock(), [0]
        threading = __import__("threading")
        stop = threading.Event()
        me, real_sleep = threading.get_ident(), time.sleep

        def sleep(s):
            # time.sleep is patched process-wide: a background thread left by another test (a pump, a listener) must not
            # advance this fake clock or use up the step numbers. Only the pump running in this thread counts (TEST-KEYLOG-FLAKE-01).
            if threading.get_ident() != me:
                return real_sleep(s)
            clock.t += 1.0
            n[0] += 1
            if n[0] in steps:
                steps[n[0]]()
            if n[0] >= total:
                stop.set()
        self.mcp.write = lambda e: None
        err = io.StringIO()
        with contextlib.redirect_stderr(err), mock.patch.object(self.mcp, "_KEYLOG_CLOCK", lambda: clock.t), mock.patch.object(self.mcp.time, "sleep", sleep):
            self.mcp.channel_pump(str(self.inbox), stop=stop, poll=0.05)
        return events(err.getvalue(), "inbox-key-unusable")

    def key(self, mode=0o600, doc=None):
        p = Path(str(self.inbox) + ".key")
        p.write_text(json.dumps(doc or KEYDOC))
        os.chmod(p, mode)

    def setUp(self):
        super().setUp()
        self.append(self.inbox, {"id": "a", "text": "a"})
        self.key(0o644)   # loose: unusable

    def test_a_burst_gives_one_line_and_61_seconds_later_one_with_the_suppressed_count(self):
        lines = self.run_pump({}, 30)
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual((lines[0]["level"], lines[0]["error_code"], lines[0]["component"]), ("ERROR", "E_INBOX_KEY_UNUSABLE", "oss-mcp"))
        self.assertNotIn("suppressed", lines[0])
        lines = self.run_pump({}, 61)
        self.assertEqual(len(lines), 2, lines)
        self.assertEqual(lines[1]["suppressed"], 59)

    def test_a_recovery_resets_the_limit(self):
        lines = self.run_pump({3: lambda: self.key(0o600), 5: lambda: (self.append(self.inbox, {"id": "b", "text": "b"}), self.key(0o644))}, 9)
        self.assertEqual(len(lines), 2, lines)                  # the first failure, and the new failure right after recovering (1 s later, not 60)
        self.assertTrue(all("suppressed" not in x for x in lines), lines)

    def test_sleeps_from_other_threads_do_not_move_the_fake_clock(self):
        # TEST-KEYLOG-FLAKE-01: time.sleep is patched process-wide, so a leftover thread from another test could use up step numbers;
        # here a foreign thread sleeps twice right after the recovery, which made steps 4 and 5 run with no pump poll in between (1 line, not 2).
        def foreign():
            th = __import__("threading").Thread(target=lambda: (time.sleep(0.001), time.sleep(0.001)))
            th.start()
            th.join()
        lines = self.run_pump({3: lambda: (self.key(0o600), foreign()), 5: lambda: (self.append(self.inbox, {"id": "b", "text": "b"}), self.key(0o644))}, 9)
        self.assertEqual(len(lines), 2, lines)

    def test_a_changed_error_text_logs_at_once(self):
        lines = self.run_pump({3: lambda: (Path(str(self.inbox) + ".key").write_text("not json"), os.chmod(str(self.inbox) + ".key", 0o600))}, 6)
        self.assertEqual([x["error"] for x in lines], ["inbox key is not an owner-only regular file; re-run `oss join`", "inbox key file is corrupt; re-run `oss join`"])

    def test_the_limiter_alone(self):
        t = [0.0]
        lim = self.mcp.KeyLogLimiter(lambda: t[0], 60.0)
        self.assertEqual(lim.fail("x"), {"error": "x"})
        self.assertIsNone(lim.fail("x"))
        self.assertEqual(lim.fail("y"), {"error": "y"})
        t[0] = 59.9
        self.assertIsNone(lim.fail("y"))
        t[0] = 60.0
        self.assertEqual(lim.fail("y"), {"error": "y", "suppressed": 1})
        lim.ok()
        self.assertEqual(lim.fail("y"), {"error": "y"})


if __name__ == "__main__":
    unittest.main()
