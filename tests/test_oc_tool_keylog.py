"""OC-TOOL-KEYLOG-RATE-01: the oss_inbox tool path (list and by id) logs `inbox-key-unusable` through the same KeyLogLimiter as the pump and the pull reader:
once per 60 s per inbox, then one line with `suppressed`. Only the logging is limited: the tool's answer is the same on every call.
Time is an injected clock (oss_mcp._KEYLOG_CLOCK), never real sleeping. Fakes only: temp dirs and a synthetic key."""
import contextlib, io, json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_hmac import Base  # noqa: E402
import bridged as b  # noqa: E402

LOOSE = "inbox key is not an owner-only regular file; re-run `oss join`"
CORRUPT = "inbox key file is corrupt; re-run `oss join`"


def events(text, name="inbox-key-unusable"):
    return [r for r in (json.loads(x) for x in text.splitlines() if x.startswith("{")) if r.get("event") == name]


class ToolKeyLog(Base):
    def setUp(self):
        super().setUp()
        self.t = [1000.0]
        for p in (mock.patch.object(self.mcp, "CHANNEL_INBOX", str(self.inbox)), mock.patch.object(self.mcp, "INBOX_MODE", "pull"),
                  mock.patch.object(self.mcp, "_KEYLOG_CLOCK", lambda: self.t[0])):
            p.start()
            self.addCleanup(p.stop)
        self.mcp._TOOL_KEYLOG.clear()
        self.inbox.write_text(json.dumps({"id": "a", "text": "a"}) + "\n")
        self.pull.write_text(json.dumps({"id": "b", "text": "b"}) + "\n")
        self.key(0o644)                                    # loose: unusable

    def key(self, mode=0o600, text=None, inbox=None):
        p = Path(str(inbox or self.inbox) + ".key")
        p.write_text(text if text is not None else json.dumps({"v": 1, "key": bytes(range(100, 132)).hex(), "created": 0, "legacy": {}}))
        os.chmod(p, mode)

    def call(self, args=None, tool_inbox=None):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            if tool_inbox:
                with mock.patch.object(self.mcp, "CHANNEL_INBOX", str(tool_inbox)):
                    out = self.mcp.inbox_tool(args or {})
            else:
                out = self.mcp.inbox_tool(args or {})
        return out, events(err.getvalue())

    def burst(self, n, tool_inbox=None):
        outs, lines = [], []
        for i in range(n):
            out, ev = self.call({"id": "a"} if i % 2 else {"mark_read": False}, tool_inbox)   # list and by id alternate
            outs.append((i % 2, out))
            lines += ev
        return outs, lines

    def test_a_burst_of_tool_calls_gives_one_line_with_the_pump_fields(self):
        _, lines = self.burst(30)
        self.assertEqual(len(lines), 1, lines)
        ev = lines[0]
        self.assertEqual((ev["level"], ev["error_code"], ev["component"], ev["error"]), ("ERROR", "E_INBOX_KEY_UNUSABLE", "oss-mcp", LOOSE))
        self.assertNotIn("suppressed", ev)

    def test_61_seconds_later_on_the_injected_clock_one_more_line_carries_the_suppressed_count(self):
        self.burst(30)
        self.t[0] += 61.0
        _, lines = self.burst(5)
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(lines[0]["suppressed"], 29)                 # 29 held back in the first burst; the line that logs is not counted
        self.t[0] += 61.0
        _, lines = self.burst(3)
        self.assertEqual([x.get("suppressed") for x in lines], [4])  # then 4 from the second burst
        self.t[0] += 59.0                                            # not yet 60 s since that line
        self.assertEqual(self.burst(4)[1], [])

    def test_separate_inboxes_are_limited_separately(self):
        other = self.d / "b" / "inbox.jsonl"
        other.parent.mkdir()
        other.write_text(json.dumps({"id": "z", "text": "z"}) + "\n")
        self.key(0o644, inbox=other)
        _, first = self.burst(10)
        _, second = self.burst(10, tool_inbox=other)
        self.assertEqual((len(first), len(second)), (1, 1), "the other inbox's first failure logs at once")
        _, again = self.burst(10)
        self.assertEqual(again, [], "and the first inbox is still held back")
        self.assertEqual(len(self.mcp._TOOL_KEYLOG), 2)

    def test_the_tools_answer_is_the_same_on_every_call_logged_or_not(self):
        outs, lines = self.burst(30)
        self.assertEqual(len(lines), 1)
        for kind in (0, 1):
            answers = {json.dumps(o) for k, o in outs if k == kind}
            self.assertEqual(len(answers), 1, answers)
            (is_err, text), = [o for k, o in outs if k == kind][:1]
            self.assertTrue(is_err)
            self.assertIn("the inbox cannot be verified", text)
            self.assertIn(LOOSE, text)
            self.assertIn("no message was read", text)
        self.t[0] += 120.0
        out, lines = self.call({"mark_read": False})                  # the call that logs again answers the same
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.dumps(out), json.dumps([o for k, o in outs if k == 0][0]))

    def test_a_changed_error_text_logs_at_once(self):
        self.burst(5)
        self.key(0o600, text="not json")                              # now corrupt, not loose
        _, lines = self.burst(5)
        self.assertEqual([x["error"] for x in lines], [CORRUPT])
        self.assertNotIn("suppressed", lines[0])

    def test_a_call_that_gets_through_is_a_recovery_and_the_next_failure_logs_at_once(self):
        self.burst(5)
        self.key(0o600)                                               # a valid key: the read works
        (is_err, _text), lines = self.call({"mark_read": False})
        self.assertEqual((is_err, lines), (False, []))
        self.key(0o644)                                               # broken again, 1 s later: not 60
        self.t[0] += 1.0
        _, lines = self.burst(3)
        self.assertEqual(len(lines), 1, lines)
        self.assertNotIn("suppressed", lines[0])

    def test_a_missing_key_for_a_joined_agent_is_limited_the_same_way(self):
        os.environ["AB_INBOX_SIGNED"] = "1"
        self.addCleanup(os.environ.pop, "AB_INBOX_SIGNED", None)
        Path(str(self.inbox) + ".key").unlink()
        _, lines = self.burst(12)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("inbox key is missing", lines[0]["error"])

    def test_the_tool_uses_the_pumps_limiter_class_and_clock_hook(self):
        self.burst(1)
        (lim,) = self.mcp._TOOL_KEYLOG.values()
        self.assertIsInstance(lim, self.mcp.KeyLogLimiter)
        self.assertEqual(lim.every, 60.0)
        self.assertEqual(lim.clock(), self.t[0], "its clock is the injectable _KEYLOG_CLOCK")


if __name__ == "__main__":
    unittest.main()
