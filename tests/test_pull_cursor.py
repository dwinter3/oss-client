"""PULL-CURSOR-02: the pull reader's cursor (and the channel pump's) has the hosted service's rules: '<ino>:<off>:<head_len>:<sha256>', 0600, atomic,
untrusted file resets with legacy off for that role, a replaced file resets and revokes through inbox_sig, the old two-field line still loads, and the
events carry stable error_codes."""
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_hmac import FORGED, Base  # noqa: E402
import bridged as b  # noqa: E402


def events(text):
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def texts(msgs):
    return [m.split("\n")[1] for m in msgs]


class PullCursor(Base):
    def setUp(self):
        super().setUp()
        self.cur = Path(str(self.pull) + ".cursor")
        self.keyp = Path(b.inbox_key_path(self.inbox))

    def rec(self, n, text=None):
        return json.dumps({"id": n, "text": text or n}) + "\n"

    def with_legacy(self, *names):
        self.pull.write_text("".join(self.rec(n, "legacy " + n) for n in names))
        b.ensure_inbox_key(self.inbox)                       # the pull slot covers these bytes

    def legacy(self):
        return json.loads(self.keyp.read_text())["legacy"]

    def test_a_restart_resumes_at_the_cursor_with_no_replay_and_no_skip(self):
        self.pull.write_text(self.rec("a") + self.rec("b"))
        self.assertEqual(texts(self.pulls()), ["a", "b"])
        self.assertEqual(self.pulls(), [])
        with open(self.pull, "a") as fh:
            fh.write(self.rec("c"))
        self.assertEqual(texts(self.pulls()), ["c"])

    def test_the_cursor_is_one_line_0600_with_a_head_digest(self):
        self.pull.write_text(self.rec("a"))
        self.pulls()
        f = self.cur.read_text().split(":")
        self.assertEqual((len(f), f[0], f[1]), (4, str(self.pull.stat().st_ino), str(self.pull.stat().st_size)))
        self.assertEqual(len(self.cur.read_text().splitlines()), 1)
        self.assertEqual(self.cur.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.cur.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_a_peek_does_not_move_the_cursor(self):
        self.pull.write_text(self.rec("a"))
        self.assertEqual(texts(self.pulls(mark=False)), ["a"])
        self.assertFalse(self.cur.exists())
        self.assertEqual(texts(self.pulls()), ["a"])

    def test_an_old_two_field_cursor_still_loads(self):
        self.pull.write_text(self.rec("a") + self.rec("b"))
        self.cur.write_text(f"{self.pull.stat().st_ino}:{len(self.rec('a'))}")
        self.cur.chmod(0o600)
        self.assertEqual(texts(self.pulls()), ["b"])
        self.assertEqual(len(self.cur.read_text().split(":")), 4, "rewritten in the new form")

    def test_a_rotate_during_downtime_starts_at_zero_on_the_new_inode(self):
        self.pull.write_text(self.rec("a") + self.rec("b"))
        self.pulls()
        side = self.d / "a" / "side"
        side.write_text(self.rec("x") + self.rec("y") + self.rec("z"))
        os.replace(side, self.pull)
        self.assertEqual(texts(self.pulls()), ["x", "y", "z"])
        self.assertIn("pull-inbox-replaced", self.pull_err)
        self.assertEqual(self.cur.read_text().split(":")[0], str(self.pull.stat().st_ino))

    def test_a_truncate_during_downtime_starts_at_zero_and_revokes_the_pull_role(self):
        self.with_legacy("old1", "old2")
        self.assertEqual(len(self.pulls()), 2)
        with open(self.pull, "r+b") as fh:
            fh.truncate(0)
        with open(self.pull, "a") as fh:
            fh.write(json.dumps({"id": "f", "text": FORGED}) + "\n")      # an unsigned record inside the old range
        self.assertEqual(self.pulls(), [])
        self.assertNotIn("pull", self.legacy())

    def test_a_same_inode_refill_is_caught_by_the_head_digest(self):
        self.with_legacy("old1", "old2")
        self.pulls()
        ino, n = self.pull.stat().st_ino, self.pull.stat().st_size
        with open(self.pull, "r+b") as fh:                                  # same inode, same size, different first bytes
            fh.write(b'{"id": "Z", "text": "EVIL"}\n'.ljust(n, b" ")[:n])
        self.assertEqual(self.pull.stat().st_ino, ino)
        self.assertEqual(self.pulls(), [])
        self.assertNotIn("pull", self.legacy())

    def test_a_corrupt_cursor_resets_safely_with_a_log_line_and_legacy_off(self):
        for body in ("garbage", "1:2:3", "-1:5", "1:2:3:" + "z" * 64, "9" * 5000, "5:5:0:" + "a" * 64):
            with self.subTest(body=body[:20]):
                self.keyp.unlink(missing_ok=True)
                Path(b._sig.keyed_marker_path(self.keyp)).unlink(missing_ok=True)   # SEC-INBOX-RECREATE-01: a deleted key leaves its marker; this loop wants a FIRST creation each time
                self.with_legacy("old1")
                self.cur.write_text(body)
                self.cur.chmod(0o600)
                self.assertEqual(self.pulls(), [], "legacy is off after an untrusted cursor: the old unsigned bytes are not delivered")
                self.assertIn("pull-cursor-unusable", self.pull_err)
                self.assertNotIn("pull", self.legacy())

    def test_a_loose_or_symlinked_cursor_is_not_trusted_and_never_written_through(self):
        self.with_legacy("old1")
        self.cur.write_text(f"{self.pull.stat().st_ino}:{self.pull.stat().st_size}")
        self.cur.chmod(0o644)
        self.assertEqual(self.pulls(), [])
        self.assertIn('"loose"', self.pull_err)
        self.cur.unlink()
        link = self.d / "a" / "elsewhere"
        link.write_text("keep")
        self.cur.symlink_to(link)
        self.pulls()
        self.assertIn('"symlink"', self.pull_err)
        self.assertEqual(link.read_text(), "keep")
        self.assertTrue(self.cur.is_symlink())

    def test_the_pull_and_pump_cursors_are_independent(self):
        self.inbox.write_text(self.rec("c1") + self.rec("c2"))
        self.pull.write_text(self.rec("p1"))
        self.assertEqual(self.pump(), ["c1", "c2"])
        self.assertEqual(texts(self.pulls()), ["p1"])
        pump_cur = Path(str(self.inbox) + ".cursor")
        self.assertNotEqual(pump_cur.read_text(), self.cur.read_text())
        before = pump_cur.read_text()
        with open(self.pull, "a") as fh:
            fh.write(self.rec("p2"))
        self.assertEqual(texts(self.pulls()), ["p2"])
        self.assertEqual(pump_cur.read_text(), before, "reading the pull file never moves the pump's cursor")
        self.cur.write_text("garbage")                       # ruining one leaves the other alone
        self.cur.chmod(0o600)
        self.pulls()
        self.assertEqual(pump_cur.read_text(), before)

    def test_a_reader_that_cannot_rewrite_the_key_still_drops_the_role_in_process(self):
        from unittest import mock
        import inbox_sig
        self.with_legacy("old1")
        self.pulls()
        with open(self.pull, "r+b") as fh:
            fh.truncate(0)
        with open(self.pull, "a") as fh:
            fh.write(json.dumps({"id": "f", "text": FORGED}) + "\n")
        with mock.patch.object(inbox_sig, "_edit", lambda k, fn: False):
            self.assertEqual(self.pulls(), [])
        self.assertIn("pull", self.legacy(), "a non-owner leaves the key file alone")

    def test_an_untrusted_cursor_drops_the_role_in_process_even_when_the_key_cannot_be_rewritten(self):
        """Only the cursor is wrong here: the file, its inode and its bytes are exactly what the legacy slot describes, so the slot would still match."""
        from unittest import mock
        import inbox_sig
        self.with_legacy("old1")
        self.cur.write_text("garbage")
        self.cur.chmod(0o600)
        with mock.patch.object(inbox_sig, "_edit", lambda k, fn: False):
            self.assertEqual(self.pulls(), [])
        self.assertIn("pull", self.legacy(), "a non-owner leaves the key file alone")

    def test_the_daemon_reads_the_new_cursor_form(self):
        self.inbox.write_text(self.rec("a"))
        self.pump()
        self.assertEqual(b._cursor_of(self.inbox), (self.inbox.stat().st_ino, self.inbox.stat().st_size))


class PumpCursorParity(Base):
    """The channel pump gets the same rules."""

    def setUp(self):
        super().setUp()
        self.cur = Path(str(self.inbox) + ".cursor")
        self.keyp = Path(b.inbox_key_path(self.inbox))

    def rec(self, n, text=None):
        return json.dumps({"id": n, "text": text or n}) + "\n"

    def legacy(self):
        return json.loads(self.keyp.read_text())["legacy"]

    def test_a_restart_resumes_and_a_refill_under_one_inode_is_caught(self):
        self.inbox.write_text(self.rec("old1", "legacy one") + self.rec("old2", "legacy two"))
        b.ensure_inbox_key(self.inbox)
        self.assertEqual(self.pump(), ["legacy one", "legacy two"])
        self.assertEqual(self.pump(), [])
        n = self.inbox.stat().st_size
        with open(self.inbox, "r+b") as fh:
            fh.write(b'{"id": "Z", "text": "EVIL"}\n'.ljust(n, b" ")[:n])
        self.assertEqual(self.pump(), [])
        self.assertNotIn("inbox", self.legacy())
        self.assertIn("channel-inbox-replaced", self.pump_err)

    def test_an_untrusted_pump_cursor_resets_with_legacy_off(self):
        self.inbox.write_text(self.rec("old1", "legacy one"))
        b.ensure_inbox_key(self.inbox)
        self.cur.write_text("garbage")
        self.cur.chmod(0o600)
        self.assertEqual(self.pump(), [])
        self.assertIn("channel-cursor-unusable", self.pump_err)
        self.assertNotIn("inbox", self.legacy())

    def test_an_untrusted_pump_cursor_drops_the_role_in_process_even_when_the_key_cannot_be_rewritten(self):
        from unittest import mock
        import inbox_sig
        self.inbox.write_text(self.rec("old1", "legacy one"))
        b.ensure_inbox_key(self.inbox)
        self.cur.write_text("garbage")
        self.cur.chmod(0o600)
        with mock.patch.object(inbox_sig, "_edit", lambda k, fn: False):
            self.assertEqual(self.pump(), [])
        self.assertIn("inbox", self.legacy())

    def test_the_old_pump_cursor_still_loads(self):
        self.inbox.write_text(self.rec("a") + self.rec("b"))
        self.cur.write_text(f"{self.inbox.stat().st_ino}:{len(self.rec('a'))}")
        self.cur.chmod(0o600)
        self.assertEqual(self.pump(), ["b"])


class ErrorCodes(Base):
    """PUMP-LOG-CODE-01 ported: stable level and error_code on the reader's events."""

    def setUp(self):
        super().setUp()
        self.cur = Path(str(self.pull) + ".cursor")
        self.pcur = Path(str(self.inbox) + ".cursor")

    def one(self, text, name):
        got = [e for e in events(text) if e["event"] == name]
        self.assertTrue(got, (name, text))
        return got[0]

    def test_pull_events(self):
        self.pull.write_text('{"id": "a", "text": "a"}\n')
        self.cur.write_text("garbage")
        self.cur.chmod(0o600)
        self.pulls()
        e = self.one(self.pull_err, "pull-cursor-unusable")
        self.assertEqual((e["level"], e["error_code"], e["component"], e["reason"]), ("WARN", "W_PULL_CURSOR_UNUSABLE", "oss-mcp", "corrupt"))
        self.pulls()
        side = self.d / "a" / "side"
        side.write_text('{"id": "x", "text": "x"}\n' * 4)
        os.replace(side, self.pull)
        self.pulls()
        e = self.one(self.pull_err, "pull-inbox-replaced")
        self.assertEqual((e["level"], e["error_code"]), ("WARN", "W_PULL_INBOX_REPLACED"))

    def test_pump_events(self):
        self.inbox.write_text('{"id": "a", "text": "a"}\n')
        self.pcur.write_text("garbage")
        self.pcur.chmod(0o600)
        self.pump()
        e = self.one(self.pump_err, "channel-cursor-unusable")
        self.assertEqual((e["level"], e["error_code"]), ("WARN", "W_CHANNEL_CURSOR_UNUSABLE"))
        side = self.d / "a" / "side"
        side.write_text('{"id": "x", "text": "x"}\n' * 5)
        os.replace(side, self.inbox)
        self.pump()
        e = self.one(self.pump_err, "channel-inbox-replaced")
        self.assertEqual((e["level"], e["error_code"]), ("WARN", "W_CHANNEL_INBOX_REPLACED"))

    def test_key_unusable_is_error_and_a_rejected_record_is_warn(self):
        self.inbox.write_text("")
        b.ensure_inbox_key(self.inbox)
        self.inbox.write_text(json.dumps({"id": "evil", "text": FORGED}) + "\n")
        self.pump()
        e = self.one(self.pump_err, "inbox-record-rejected")
        self.assertEqual((e["level"], e["error_code"]), ("WARN", "W_INBOX_RECORD_REJECTED"))
        Path(b.inbox_key_path(self.inbox)).chmod(0o644)
        self.pcur.unlink(missing_ok=True)
        self.pump()
        e = self.one(self.pump_err, "inbox-key-unusable")
        self.assertEqual((e["level"], e["error_code"]), ("ERROR", "E_INBOX_KEY_UNUSABLE"))

    def test_info_events_carry_no_code_and_no_line_leaks_a_key_or_path(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.mcp._log("channel-skipped-record", offset=5)
            self.mcp._log("channel-stdout-failed", error="BrokenPipeError")
            self.mcp._log("channel-pump-crashed", error="ValueError")
        got = {e["event"]: e for e in events(out.getvalue())}
        self.assertEqual(got["channel-skipped-record"]["level"], "INFO")
        self.assertNotIn("error_code", got["channel-skipped-record"])
        self.assertEqual(got["channel-stdout-failed"]["error_code"], "E_CHANNEL_STDOUT_FAILED")
        self.assertEqual(got["channel-pump-crashed"]["error_code"], "E_CHANNEL_PUMP_CRASHED")
        self.inbox.write_text('{"id": "a", "text": "a"}\n')
        b.ensure_inbox_key(self.inbox)
        self.pcur.write_text("garbage")
        self.pcur.chmod(0o600)
        self.pump()
        self.assertNotIn(json.loads(Path(b.inbox_key_path(self.inbox)).read_text())["key"], self.pump_err)
        self.assertNotIn(str(self.d), self.pump_err)


if __name__ == "__main__":
    unittest.main()
