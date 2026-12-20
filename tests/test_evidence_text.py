"""OC-INBOX-EVIDENCE-TEXT-01: a keyless inbox is refused with the text that matches WHY: "lost" (the key's marker proves it existed: LOST_TEXT, unchanged),
"signed" (no key and no marker, but a signed record is in the history) and "too-large" (no key, and a file over the scan cap cannot be checked). All three
name the same command, are short (80 characters or less with a name up to 12; the log cut is KEYLOG_TEXT_MAX, see test_keylog_cut), and reach the pump, the pull reader, oss_inbox (list and by id) and the daemon.
Fakes only: temp dirs, synthetic keys, sparse files."""
import json, sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_nomarker_readpath import NoMarker, UNSIGNED  # noqa: E402
import inbox_sig as sig  # noqa: E402
import inbox_keyfile as kf  # noqa: E402

CMD = "`oss recover-key --agent "
LOST, SIGNED, BIG = kf.LOST_TEXT, kf.SIGNED_TEXT, kf.TOOLARGE_TEXT


def want(template, agent):
    return template.replace("NAME", agent)


class Texts(NoMarker):
    def agent(self):
        return self.inbox.parent.name

    def sparse(self):
        """The history is a file over the scan cap (sparse) plus an empty pull inbox; key and markers gone."""
        for p in (self.inbox, self.pull):
            Path(p).write_bytes(b"")
        with open(self.inbox, "r+b") as fh:
            fh.truncate(kf.MAC_SCAN_HARD_CAP + 1)
        self.lose_key_and_markers()

    def every_text(self, ids=("s-1",)):
        """What each refusing reader says: {path: text}."""
        out = {}
        self.pump_err = ""
        self.r_pump()
        out["pump"] = [json.loads(ln)["error"] for ln in self.pump_err.splitlines() if ln.startswith("{") and '"inbox-key-unusable"' in ln]
        for name, fn in (("pull", lambda: self.pulls()), ("byid", lambda: self.mcp.find_message(str(self.inbox), ids[0]))):
            try:
                fn()
            except sig.InboxKeyLost as e:
                out[name] = [str(e)]
        out["tool"] = [self.mcp.inbox_tool({"id": ids[0]})[1]]
        self.r_daemon(ids[0])
        out["daemon"] = [kw["error"] for ev, kw in self.logs if ev == "inbox-key-unusable"]
        return out

    def assert_all(self, texts, template):
        self.assertLessEqual(len(want(template, self.agent())), 80)
        for path, got in texts.items():
            exp = want(template, "agent-a" if path == "daemon" and template != LOST else self.agent())   # the keyless texts name the daemon adapter's agent; a lost key (unchanged) names the directory
            self.assertTrue(got, f"{path} said nothing")
            if path == "tool":
                self.assertIn(f"({exp})", got[0], path)
            else:
                self.assertEqual(set(got), {exp}, path)

    def test_signed_history_with_no_key_and_no_marker_says_signed_history_everywhere(self):
        self.history("signed")
        texts = self.every_text()
        self.assert_all(texts, SIGNED)
        self.assertEqual(set(texts), {"pump", "pull", "byid", "tool", "daemon"})

    def test_a_file_over_the_cap_says_too_large_everywhere(self):
        self.sparse()
        self.assert_all(self.every_text(), BIG)

    def test_a_lost_key_with_its_marker_keeps_the_original_text_everywhere(self):
        self.history("signed")
        sig._write_marker(str(self.inbox) + ".key")
        texts = self.every_text()
        self.assert_all(texts, LOST)
        self.assertEqual(kf.LOST_TEXT, "inbox key removed; run `oss recover-key --agent NAME --yes`", "pinned: case (a) did not change")

    def test_all_three_name_the_same_command_and_fit_in_80_characters(self):
        for name in ("a", "agent-with-12", "sunny"):
            for reason, template in kf.REFUSAL_TEXTS.items():
                t = want(template, name)
                self.assertIn(f"run {CMD}{name} --yes`", t, reason)
                self.assertLessEqual(len(t), 80, t)
        self.assertEqual(set(kf.REFUSAL_TEXTS), {"lost", "signed", "too-large"})
        self.assertEqual(len({*kf.REFUSAL_TEXTS.values()}), 3)

    def test_the_exception_carries_the_reason_and_the_event_names_are_unchanged(self):
        self.history("signed")
        events = []
        old = sig.on_event
        sig.on_event = lambda ev, **kw: events.append((ev, kw))
        self.addCleanup(setattr, sig, "on_event", old)
        with self.assertRaises(sig.InboxKeyLost) as cm:
            self.mcp.Verifier.load(str(self.inbox), "inbox")
        self.assertEqual(cm.exception.reason, "signed")
        self.assertEqual([e for e, _ in events], ["inbox-key-recreate-refused"])
        self.assertEqual(events[0][1]["why"], "signed")
        self.assertEqual(events[0][1]["recover"], f"oss recover-key --agent {self.agent()} --yes")

    def test_a_lost_key_event_has_no_new_field(self):
        self.history("signed")
        sig._write_marker(str(self.inbox) + ".key")
        events = []
        old = sig.on_event
        sig.on_event = lambda ev, **kw: events.append((ev, kw))
        self.addCleanup(setattr, sig, "on_event", old)
        with self.assertRaises(sig.InboxKeyLost) as cm:
            self.mcp.Verifier.load(str(self.inbox), "inbox")
        self.assertEqual(cm.exception.reason, "lost")
        self.assertEqual(set(events[0][1]), {"agent", "recover"})

    def test_the_daemon_limits_each_text_separately(self):
        self.history("signed")
        now = [1000.0]
        ch = self.chan(signed=False)
        ch.keylog_clock = lambda: now[0]
        for _ in range(3):
            ch.has("s-1")
        first = [kw for ev, kw in self.logs if ev == "inbox-key-unusable"]
        self.assertEqual(len(first), 1, "the same text is held back inside 60 s")
        self.assertEqual(first[0]["error"], want(SIGNED, "agent-a"))
        self.sparse()                                              # the reason changes: a different text is logged at once
        ch.has("s-1")
        texts = [kw["error"] for ev, kw in self.logs if ev == "inbox-key-unusable"]
        self.assertEqual(texts, [want(SIGNED, "agent-a"), want(BIG, "agent-a")])
        ch.has("s-1")
        self.assertEqual(len([1 for ev, _ in self.logs if ev == "inbox-key-unusable"]), 2, "and that text is held back too")

    def test_an_unsigned_only_history_is_still_delivered_and_says_nothing(self):
        self.history("unsigned")
        self.assertIsNone(kf.keyless_reason(str(self.inbox), str(self.pull)))
        texts, stopped = self.r_pump()
        self.assertFalse(stopped)

    def test_signed_evidence_wins_over_a_too_large_file_when_both_are_present(self):
        self.history("signed")
        self.assertEqual(kf.keyless_reason(str(self.inbox), str(self.pull)), "signed")
        with open(self.inbox, "ab") as fh:
            fh.truncate(kf.MAC_SCAN_HARD_CAP + 1)                 # the main file is now over the cap; the pull inbox still has the mac line
        self.assertEqual(kf.keyless_reason(str(self.inbox), str(self.pull)), "signed")


if __name__ == "__main__":
    unittest.main()
