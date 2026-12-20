"""TEST-INBOX-READPATH-NOMARKER-01 (phase 1: pins only, no runtime change): what every inbox reader does TODAY when the key is gone, there is no marker
(neither `<inbox>.keyed` nor the central one) and the inbox holds unsigned lines, signed lines, or both; with AB_INBOX_SIGNED unset and set.

A later runtime change (phase 2: fail closed for a signed or ambiguous history) will change some of these results on purpose, and each test name says
which behaviour it pins, so that shows up as a deliberate edit here. Test names containing FINDING pin a behaviour the lead's rule calls unsafe: signed
(or mixed) history lines are DELIVERED with no key at all.

Readers: the channel pump, the pull reader (oss_inbox list), oss_inbox by id (oss_mcp.find_message), and the daemon's delivery check (ClaudeChannel.has).
Fakes only: temp dirs and synthetic keys the test makes; no Keychain, ~/.oss, network or hub."""
import contextlib, io, json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_inbox_hmac import Base  # noqa: E402
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402

UNSIGNED = {"id": "u-1", "from": "x", "to": "agent-a", "text": "unsigned line", "at": 1.0, "seq": 1}
SIGNED_TEXT = "signed line"


class NoMarker(Base):
    def setUp(self):
        super().setUp()
        for t in (mock.patch.object(self.mcp, "CHANNEL_INBOX", str(self.inbox)), mock.patch.object(self.mcp, "INBOX_MODE", "pull")):
            t.start()
            self.addCleanup(t.stop)

    # ---- histories (all with the key and both markers removed afterwards)
    def signed_record(self, mid="s-1"):
        b.ensure_inbox_key(self.inbox)
        return self.chan()._record(mid, SIGNED_TEXT, "lead")

    def lose_key_and_markers(self):
        key = Path(str(self.inbox) + ".key")
        key.unlink(missing_ok=True)
        for m in (sig.keyed_marker_path(str(key)), sig.central_marker_path(str(key))):
            if m:
                Path(m).unlink(missing_ok=True)
        self.assertFalse(key.exists())
        self.assertEqual(sig.classify_key(str(key)), ("absent", None), "no key and no marker: the key is simply absent, not lost")

    def history(self, kind):
        """Write the inbox and the pull inbox as `kind` ("unsigned", "signed", "mixed"), then remove the key and both markers."""
        if kind == "unsigned":
            lines = [UNSIGNED]                        # a key never existed here
        elif kind == "signed":
            lines = [self.signed_record("s-1")]
        else:
            lines = [UNSIGNED, self.signed_record("s-1"), dict(UNSIGNED, id="u-2", text="second unsigned")]
        for path in (self.inbox, self.pull):
            Path(path).write_text("".join((json.dumps(r) if isinstance(r, dict) else r) + "\n" for r in lines))
        self.lose_key_and_markers()
        self.before = {p.name: p.read_bytes() for p in (self.inbox, self.pull)}

    # ---- the four readers; each returns what it delivered (texts) and whether it stopped with an InboxKeyError
    def r_pump(self):
        texts = self.pump(wait=1.0)
        return texts, "inbox-key-unusable" in self.pump_err

    def r_pull(self):
        try:
            return [m for m in self.pulls()], False
        except sig.InboxKeyError:
            return [], True

    def r_byid(self, mid):
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                out = self.mcp.find_message(str(self.inbox), mid)
        except sig.InboxKeyError:
            return [], True
        return ([out] if out else []), False

    signed_daemon = False

    def r_daemon(self, mid):
        self.logs.clear()
        found = self.chan(signed=self.signed_daemon).has(mid)
        return found, any(ev == "inbox-key-unusable" for ev, _ in self.logs)

    def untouched(self):
        self.assertEqual({p.name: p.read_bytes() for p in (self.inbox, self.pull)}, self.before, "no reader writes the inbox files")
        self.assertFalse(Path(str(self.inbox) + ".key").exists(), "no reader creates a key")
        self.assertFalse(Path(sig.keyed_marker_path(str(self.inbox) + ".key")).exists(), "no reader writes a marker")

    def survey(self, ids):
        """{reader: result} for the four readers over the files as they are."""
        texts_p, stopped_p = self.r_pump()
        msgs, stopped_l = self.r_pull()
        out = {"pump": (texts_p, stopped_p), "pull": (msgs, stopped_l)}
        for mid in ids:
            out["byid:" + mid] = self.r_byid(mid)
            out["daemon:" + mid] = self.r_daemon(mid)
        return out

    def delivered(self, res, needle):
        return {k: (bool(v[0]) if k.startswith(("byid", "daemon")) else any(needle in t for t in v[0])) for k, v in res.items()}

    def stopped(self, res):
        return {k: v[1] for k, v in res.items()}


class SignedUnset(NoMarker):
    """AB_INBOX_SIGNED unset: a machine that never required signing. No key, no marker, nothing to say the history was ever signed."""

    def test_a_only_unsigned_lines_are_delivered_by_every_reader_when_the_key_is_gone_and_signing_is_not_required(self):
        self.history("unsigned")
        res = self.survey(["u-1"])
        self.assertEqual(res["pump"], (["unsigned line"], False))
        self.assertEqual(len(res["pull"][0]), 1)
        self.assertIn("unsigned line", res["pull"][0][0])
        self.assertEqual(res["byid:u-1"][1:], (False,))
        self.assertTrue(res["byid:u-1"][0])
        self.assertEqual(res["daemon:u-1"], (True, False))
        self.assertFalse(any(self.stopped(res).values()))
        self.untouched()

    def test_finding_b_signed_history_lines_are_delivered_by_every_reader_with_no_key_no_marker_and_signing_not_required(self):
        # FINDING: the key and both markers are gone, the lines carry a mac, and the readers deliver them: there is no mac scan on the read path.
        self.history("signed")
        res = self.survey(["s-1"])
        self.assertEqual(res["pump"], ([SIGNED_TEXT], False))
        self.assertEqual(len(res["pull"][0]), 1)
        self.assertIn(SIGNED_TEXT, res["pull"][0][0])
        self.assertTrue(res["byid:s-1"][0])
        self.assertEqual(res["daemon:s-1"], (True, False))
        self.assertFalse(any(self.stopped(res).values()), "no reader stops or says anything about the missing key")
        self.untouched()

    def test_finding_c_mixed_history_lines_signed_and_unsigned_are_all_delivered_when_the_key_is_gone_and_signing_is_not_required(self):
        # FINDING: the ambiguous history is read exactly like an unsigned one.
        self.history("mixed")
        res = self.survey(["u-1", "s-1", "u-2"])
        self.assertEqual(res["pump"], (["unsigned line", SIGNED_TEXT, "second unsigned"], False))
        joined = "".join(res["pull"][0])
        for text in ("unsigned line", SIGNED_TEXT, "second unsigned"):
            self.assertIn(text, joined)
        for mid in ("u-1", "s-1", "u-2"):
            self.assertTrue(res["byid:" + mid][0], mid)
            self.assertEqual(res["daemon:" + mid], (True, False), mid)
        self.assertFalse(any(self.stopped(res).values()))
        self.untouched()

    def test_a_forged_unsigned_line_appended_to_a_keyless_markerless_inbox_is_delivered_too(self):
        # the same hole seen from the attacker's side: delete the key and markers, append a line, and it is read as a message
        self.history("signed")
        with open(self.inbox, "a") as fh:
            fh.write(json.dumps({"id": "forged-1", "text": "FORGED"}) + "\n")
        texts, _ = self.r_pump()
        self.assertEqual(texts, [SIGNED_TEXT, "FORGED"])
        self.assertTrue(self.r_daemon("forged-1")[0])

    def test_no_reader_scans_for_a_mac_on_the_read_path(self):
        self.history("signed")
        with mock.patch.object(sig, "history_has_mac", side_effect=AssertionError("mac scan"), create=True), \
             mock.patch.object(sig, "_has_mac_lines", side_effect=AssertionError("mac scan"), create=True):
            res = self.survey(["s-1"])
        self.assertTrue(res["byid:s-1"][0])
        # the only place that looks for a mac in a history is key creation (ensure_inbox_key), which no reader calls
        for reader in (self.r_pump, self.r_pull):
            with mock.patch.object(sig, "ensure_inbox_key", side_effect=AssertionError("a reader created a key"), create=True), \
                 mock.patch.object(b, "ensure_inbox_key", side_effect=AssertionError("a reader created a key"), create=True):
                reader()
        self.untouched()


class RecoveryWorksWithoutAMarker(NoMarker):
    def test_recover_key_on_a_keyless_markerless_inbox_makes_a_key_that_trusts_no_old_line_and_leaves_the_bytes(self):
        # the recovery command the docs give works when the key is simply absent: it does not need a marker or a lost-key refusal first
        self.history("mixed")
        sig.recover_inbox_key(self.inbox, self.pull)
        doc = json.loads(Path(str(self.inbox) + ".key").read_text())
        self.assertEqual(doc["legacy"], {})
        self.assertEqual({p.name: p.read_bytes() for p in (self.inbox, self.pull)}, self.before, "inbox bytes untouched")
        texts, _ = self.r_pump()
        self.assertEqual(texts, [], "old unsigned and old-key-signed lines are all rejected now")
        self.chan().inject("fresh", "n-1", "lead")
        self.assertEqual(self.r_pump()[0], ["fresh"])


class SignedSet(NoMarker):
    """AB_INBOX_SIGNED=1 (set from agent.json for a joined agent): a missing key stops every reader, whatever the history."""

    signed_daemon = True        # the daemon's own switch is ClaudeChannel(signed=True) (spec inbox_signed), not the environment; both are set here

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"AB_INBOX_SIGNED": "1"})
        env.start()
        self.addCleanup(env.stop)

    def check_readers_stop(self, res, ids):
        """The three reader processes (pump, pull, oss_inbox by id) read nothing and report the missing key."""
        self.assertEqual(res["pump"], ([], True))
        self.assertEqual(res["pull"], ([], True))
        for mid in ids:
            self.assertEqual(res["byid:" + mid], ([], True), mid)
        self.untouched()

    def check_daemon_finding(self, res, ids):
        # FINDING: the daemon's delivery check (has/where/_ids) never consults `signed`: with no key at all it counts every line it finds as delivered,
        # signed or not, even for a joined agent. The write path (inject) is the one that refuses without a key (pinned below).
        for mid in ids:
            self.assertEqual(res["daemon:" + mid], (True, False), mid)

    def test_a_only_unsigned_lines_the_readers_stop_and_report_the_missing_key_when_signing_is_required(self):
        self.history("unsigned")
        res = self.survey(["u-1"])
        self.check_readers_stop(res, ["u-1"])
        self.check_daemon_finding(res, ["u-1"])

    def test_b_signed_history_the_readers_stop_and_report_the_missing_key_when_signing_is_required(self):
        self.history("signed")
        res = self.survey(["s-1"])
        self.check_readers_stop(res, ["s-1"])
        self.check_daemon_finding(res, ["s-1"])

    def test_c_mixed_history_the_readers_stop_and_report_the_missing_key_when_signing_is_required(self):
        self.history("mixed")
        res = self.survey(["u-1", "s-1", "u-2"])
        self.check_readers_stop(res, ["u-1", "s-1", "u-2"])
        self.check_daemon_finding(res, ["u-1", "s-1", "u-2"])

    def test_finding_the_daemon_delivery_check_counts_a_signed_history_line_as_delivered_with_no_key_even_for_a_signed_agent(self):
        self.history("signed")
        self.assertTrue(self.chan(signed=True).has("s-1"))
        self.assertEqual(self.chan(signed=True).where("s-1"), "channel")
        self.untouched()

    def test_the_daemons_write_path_refuses_without_a_key_for_a_signed_agent_and_writes_nothing(self):
        self.history("signed")
        with self.assertRaises(sig.InboxKeyError):
            self.chan(signed=True).inject("new text", "n-1", "lead")
        self.untouched()

    def test_the_message_names_the_missing_key_and_the_join_command_not_the_recovery_command(self):
        # today the required-but-absent key says "re-run oss join" (the recover-key text is for a LOST key, i.e. a marker or signed history was seen at key creation)
        self.history("signed")
        with self.assertRaises(sig.InboxKeyError) as cm:
            self.pulls()
        self.assertIn("inbox key is missing", str(cm.exception))
        self.assertIn("oss join", str(cm.exception))
        self.assertNotIsInstance(cm.exception, sig.InboxKeyLost)

    def test_no_reader_writes_the_refused_event_for_a_missing_key_without_a_marker(self):
        self.history("signed")
        events = []
        with mock.patch.object(sig, "on_event", lambda ev, **kw: events.append(ev)):
            self.survey(["s-1"])
        self.assertNotIn("inbox-key-recreate-refused", events, "that event needs a marker or a mac seen when a key is created")


class Contrast(NoMarker):
    """The same signed history WITH one marker left is refused by every reader (the #114 behaviour this phase documents against)."""

    def test_a_signed_history_with_the_sibling_marker_still_present_is_a_lost_key_and_nothing_is_delivered(self):
        self.history("signed")
        sig._write_marker(str(self.inbox) + ".key")                 # one marker back
        with self.assertRaises(sig.InboxKeyLost):
            self.pulls()
        texts, _ = self.r_pump()
        self.assertEqual(texts, [])
        self.assertFalse(self.r_daemon("s-1")[0])             # with the marker, the daemon's check refuses the lost key too
        with self.assertRaises(sig.InboxKeyLost):
            self.mcp.find_message(str(self.inbox), "s-1")


if __name__ == "__main__":
    unittest.main()
