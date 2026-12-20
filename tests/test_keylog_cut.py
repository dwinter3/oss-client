"""OC-KEYLOG-CUT-01: the key-error text in a log field is cut at KEYLOG_TEXT_MAX (160), not 80/120, so a 48-character agent name (the longest NAME_RE allows) never loses
the end of `oss recover-key --agent NAME --yes` in the daemon's or a reader's inbox-key-unusable line. An arbitrary long exception text is still bounded, and the
60 s limiter is keyed on the full text. Plus the missing CLI test: `oss join` over a keyless signed inbox. Fakes only."""
import json, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_nomarker_readpath import NoMarker  # noqa: E402
from test_inbox_hmac import fake_run  # noqa: E402
from test_cli import Env  # noqa: E402
from oss import paths  # noqa: E402
import test_evidence_text as ev  # noqa: E402  (the module, so its test classes are not collected here)
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402
import inbox_keyfile as kf  # noqa: E402

NAME = "agent-" + "x" * 42
assert len(NAME) == 48


class LongName(NoMarker):
    def setUp(self):
        super().setUp()
        self.inbox = self.d / NAME / "inbox.jsonl"
        self.inbox.parent.mkdir()
        self.pull = Path(b.pull_path_of(self.inbox))
        p = mock.patch.object(self.mcp, "CHANNEL_INBOX", str(self.inbox))
        p.start()
        self.addCleanup(p.stop)

    def chan(self, **kw):
        return b.ClaudeChannel(self.inbox, agent=NAME, run=fake_run, **kw)

    agent = lambda self: NAME  # noqa: E731
    sparse = ev.Texts.sparse
    every_text = ev.Texts.every_text

    def command(self):
        return f"oss recover-key --agent {NAME} --yes"

    def check_logs(self, texts):
        for path in ("pump", "daemon"):
            self.assertTrue(texts[path], path)
            for t in texts[path]:
                self.assertIn(self.command(), t, f"{path} log line lost the end of the command: {t!r}")
        full = [t for t in texts["pull"] + texts["byid"]]
        for t in full:
            self.assertIn(self.command(), t)

    def test_each_of_the_three_texts_keeps_the_whole_command_in_every_log_line_with_a_48_character_name(self):
        self.assertGreater(max(len(t.replace("NAME", NAME)) for t in kf.REFUSAL_TEXTS.values()), 100)
        self.history("signed")
        self.check_logs(self.every_text())                                      # signed
        self.logs.clear()
        sig._write_marker(str(self.inbox) + ".key")
        self.check_logs(self.every_text())                                      # lost (marker present)
        self.logs.clear()
        Path(sig.keyed_marker_path(str(self.inbox) + ".key")).unlink(missing_ok=True)
        self.sparse()                                                          # too large
        self.check_logs(self.every_text())

    def test_the_daemons_other_log_site_keeps_it_too(self):
        # bridged._ids: `except InboxKeyError as e: log("inbox-key-unusable", error=str(e)[:..])`
        self.history("signed")
        sig._write_marker(str(self.inbox) + ".key")
        self.logs.clear()
        with mock.patch.object(b, "read_inbox_key", side_effect=sig.InboxKeyLost(kf.lost_text(str(self.inbox) + ".key"))):
            list(self.chan()._ids(self.inbox))
        errs = [kw["error"] for ev_, kw in self.logs if ev_ == "inbox-key-unusable"]
        self.assertEqual(len(errs), 1)
        self.assertIn(self.command(), errs[0])

    def test_an_arbitrary_long_exception_text_is_still_cut(self):
        self.assertEqual(kf.KEYLOG_TEXT_MAX, 160)
        self.assertIs(b._sig.KEYLOG_TEXT_MAX, kf.KEYLOG_TEXT_MAX)
        boom = "x" * 5000
        self.history("signed")
        with mock.patch.object(b, "read_inbox_key", side_effect=sig.InboxKeyError(boom)):
            self.logs.clear()
            list(self.chan()._ids(self.inbox))
        errs = [kw["error"] for ev_, kw in self.logs if ev_ == "inbox-key-unusable"]
        self.assertEqual([len(e) for e in errs], [kf.KEYLOG_TEXT_MAX])
        # the readers' sites (pump and tool) cut the same way
        import contextlib, io
        buf = io.StringIO()
        self.mcp._TOOL_KEYLOG.clear()
        with mock.patch.object(self.mcp.Verifier, "load", side_effect=sig.InboxKeyError(boom)), contextlib.redirect_stderr(buf):
            ans = self.mcp.inbox_tool({})
        logged = [json.loads(ln)["error"] for ln in buf.getvalue().splitlines() if '"inbox-key-unusable"' in ln]
        self.assertEqual([len(e) for e in logged], [kf.KEYLOG_TEXT_MAX], "the tool's log line is cut too")
        self.assertIn(boom[:200], ans[1], "the user-facing answer is not cut")
        err = self.pump_with_failure(boom)
        self.assertEqual({len(json.loads(ln)["error"]) for ln in err.splitlines() if '"inbox-key-unusable"' in ln}, {kf.KEYLOG_TEXT_MAX})

    def pump_with_failure(self, boom):
        self.inbox.write_text(json.dumps({"id": "u-1", "text": "x"}) + "\n")
        with mock.patch.object(self.mcp.Verifier, "load", side_effect=sig.InboxKeyError(boom)):
            self.pump(wait=0.6)
        return self.pump_err

    def test_the_limiter_holds_a_repeat_within_60_s_keyed_on_the_full_text(self):
        now = [0.0]
        lim = self.mcp.KeyLogLimiter(lambda: now[0])
        text = kf.lost_text(str(self.inbox) + ".key")
        self.assertEqual(lim.fail(text), {"error": text})
        for _ in range(5):
            self.assertIsNone(lim.fail(text))
        now[0] = 61.0
        self.assertEqual(lim.fail(text), {"error": text, "suppressed": 5})
        other = kf.lost_text(str(self.inbox) + ".key", "signed")
        self.assertEqual(lim.fail(other), {"error": other}, "a different text logs at once")


class JoinOverSignedKeyless(Env):
    def test_join_over_a_keyless_markerless_inbox_with_a_signed_line_refuses_once_and_changes_nothing(self):
        ws = str(self.root / "ws")
        rc, out, err = self.join("claude", "t-sigjoin", "--workspace", ws)
        self.assertEqual(rc, 0, out + err)
        adir = paths.agent_dir("t-sigjoin")
        inbox, key = adir / "inbox.jsonl", adir / "inbox.jsonl.key"
        inbox.write_text(json.dumps({"id": "s-1", "from": "x", "to": "t-sigjoin", "text": "old", "at": 1.0, "seq": 1, "mac": "00" * 32}) + "\n")
        key.unlink()
        for m in (sig.keyed_marker_path(str(key)), sig.central_marker_path(str(key))):
            if m:
                Path(m).unlink(missing_ok=True)
        self.assertEqual(sig.classify_key(str(key)), ("absent", None))
        before = {p.name: p.read_bytes() for p in adir.iterdir() if p.is_file()}
        rc, out, err = self.join("claude", "t-sigjoin", "--workspace", ws)
        text = out + err
        self.assertEqual(rc, 1, text)
        self.assertEqual(text.count("signed history but no key"), 1, text)
        self.assertIn("oss recover-key --agent t-sigjoin --yes", text)
        self.assertNotIn("inbox key removed", text)
        self.assertNotIn("Traceback", text)
        self.assertEqual({p.name: p.read_bytes() for p in adir.iterdir() if p.is_file()}, before, "the inbox and every other file are untouched")
        self.assertFalse(key.exists(), "no key was made")


if __name__ == "__main__":
    unittest.main()
