"""SEC-DAEMON-SIGNED-CHECK-01: the daemon's delivery check (ClaudeChannel.has / where / _ids / pulled) fails closed when there is no usable key and the
agent signs (ClaudeChannel(signed=True), the spec's inbox_signed) or the inbox carries a signed record (a key existed). Before, with no key file and no marker
it counted every id-bearing line as delivered, so a forged line carrying a real message id made the daemon skip injecting the real message.

What the daemon does instead: has() is False (nothing counts as delivered), so the daemon does not skip the message; inject() then refuses to write (a
signed agent: "inbox key is missing"; the lost-key text when a marker exists) and the daemon's existing inject-failed path holds and retries it
(bounded by MAX_ATTEMPTS). Nothing is injected and nothing is written to the inbox, so there is no duplicate to storm. A legacy unsigned inbox with no signed record is unchanged.
Fakes only: temp dirs and synthetic keys; an injected clock for the log limiter."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_nomarker_readpath import NoMarker, UNSIGNED  # noqa: E402
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402

FORGED = {"id": "m-real", "from": "x", "to": "agent-a", "text": "FORGED", "at": 1.0, "seq": 9}


class Daemon(NoMarker):
    def forge(self):
        with open(self.inbox, "a") as fh:
            fh.write(json.dumps(FORGED) + "\n")

    def events(self, name="inbox-key-unusable"):
        return [kw for ev, kw in self.logs if ev == name]

    def assert_not_suppressed(self, signed=True):
        ch = self.chan(signed=signed)
        before = {p.name: p.read_bytes() for p in (self.inbox, self.pull)}
        self.assertFalse(ch.has("m-real"))
        self.assertIsNone(ch.where("m-real"))
        with self.assertRaises(sig.InboxKeyError):
            ch.inject("the real message", "m-real", "lead")       # held by the daemon's inject-failed path, not injected
        self.assertEqual({p.name: p.read_bytes() for p in (self.inbox, self.pull)}, before, "nothing was appended, so nothing can be duplicated")
        self.assertEqual(ch.pulled(), set())

    def test_signed_agent_key_deleted_forged_line_with_the_real_id_does_not_suppress_delivery(self):
        self.history("signed")
        self.forge()
        self.logs.clear()
        self.assert_not_suppressed()
        self.assertTrue(self.events(), "it says why")
        self.assertIn("inbox key is missing", self.events()[0]["error"])
        self.assertFalse(Path(str(self.inbox) + ".key").exists(), "the check does not create a key")

    def test_signed_agent_with_a_history_that_has_no_signed_line_at_all_is_refused_too(self):
        self.history("unsigned")
        self.forge()
        self.assert_not_suppressed()

    def test_signed_agent_key_unusable_loose_mode_does_not_suppress_delivery(self):
        self.history("signed")
        self.forge()
        key = Path(str(self.inbox) + ".key")
        key.write_text(json.dumps({"v": 1, "key": "00" * 32, "created": 0, "legacy": {}}))
        os.chmod(key, 0o644)
        self.logs.clear()
        ch = self.chan(signed=True)
        self.assertFalse(ch.has("m-real"))
        self.assertIn("not an owner-only", self.events()[0]["error"])

    def test_signed_agent_lost_key_with_a_marker_is_refused_with_the_refused_event(self):
        self.history("signed")
        self.forge()
        sig._write_marker(str(self.inbox) + ".key")               # a marker survived: a LOST key
        sig._REFUSED_AT.clear()                                   # that event has its own 60 s limiter, shared by the process
        self.logs.clear()
        ch = self.chan(signed=True)
        shared = []                                               # the shared signer's hook goes to whichever module installed it last (oss_mcp here)
        with mock.patch.object(sig, "on_event", lambda ev, **kw: shared.append((ev, kw))):
            self.assertFalse(ch.has("m-real"))
        self.assertEqual([ev for ev, _ in shared], ["inbox-key-recreate-refused"], shared)
        self.assertIn("inbox key removed", self.events()[0]["error"])       # and the delivery check's own refusal line
        with self.assertRaises(sig.InboxKeyLost):
            ch.inject("the real message", "m-real", "lead")

    def test_an_unsigned_adapter_whose_inbox_carries_a_signed_record_is_ambiguous_and_refused(self):
        self.history("signed")
        self.forge()
        self.logs.clear()
        ch = self.chan(signed=False)
        self.assertFalse(ch.has("m-real"))
        self.assertIn("signed history but no key", self.events()[0]["error"])   # was "holds signed records" (OC-INBOX-EVIDENCE-TEXT-01)
        self.assertIn("oss recover-key", self.events()[0]["error"])
        with self.assertRaises(sig.InboxKeyError):
            ch.inject("the real message", "m-real", "lead")     # ensure_inbox_key refuses over a nonempty inbox that carried a mac

    def test_legacy_unsigned_inbox_with_no_signed_record_is_unchanged(self):
        self.history("unsigned")
        self.forge()                                               # no mac anywhere: the old counting stays (pin (a))
        self.logs.clear()
        ch = self.chan(signed=False)
        self.assertTrue(ch.has("u-1"))
        self.assertEqual(ch.where("u-1"), "channel")
        self.assertTrue(ch.has("m-real"))
        self.assertEqual(self.events(), [])

    def test_a_signed_agent_with_a_valid_key_is_unchanged_a_bad_mac_line_is_not_counted(self):
        b.ensure_inbox_key(self.inbox)
        ch = self.chan(signed=True)
        rec = ch._record("s-9", "real", "lead")
        with open(self.inbox, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
            fh.write(json.dumps(dict(FORGED, mac="0" * 64)) + "\n")
        self.logs.clear()
        self.assertTrue(ch.has("s-9"))
        self.assertFalse(ch.has("m-real"))
        self.assertEqual([kw["reason"] for ev, kw in self.logs if ev == "inbox-record-rejected"], ["bad-mac"])
        self.assertEqual(self.events(), [])

    def test_the_log_is_rate_limited_like_the_readers(self):
        self.history("signed")
        t = [100.0]
        ch = self.chan(signed=True)
        ch.keylog_clock = lambda: t[0]
        self.logs.clear()
        for _ in range(30):
            ch.has("m-real")
        self.assertEqual(len(self.events()), 1, "a burst of checks logs once")
        t[0] += 61.0
        ch.has("m-real")
        ev = self.events()
        self.assertEqual(len(ev), 2)
        self.assertEqual(ev[1]["suppressed"], 59)                 # has() looks at two files: 30 checks = 60 refusals, the first one logged
        self.assertNotIn("suppressed", ev[0])

    def test_once_a_key_exists_again_the_check_counts_normally(self):
        self.history("signed")
        self.assertFalse(self.chan(signed=True).has("s-1"))
        # recovery makes a new key that trusts no old line; a new signed record is counted, the old ones stay uncounted
        sig.recover_inbox_key(str(self.inbox), str(self.pull))
        ch = self.chan(signed=True)
        with open(self.inbox, "a") as fh:
            fh.write(json.dumps(ch._record("n-1", "new", "lead")) + "\n")
        self.assertTrue(ch.has("n-1"))
        self.assertFalse(ch.has("s-1"))


if __name__ == "__main__":
    unittest.main()
