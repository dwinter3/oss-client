"""OC-KEY-LINK-FALLBACK-01: inbox key creation publishes with os.link; on a filesystem without hard links that fails closed with a clear InboxKeyError.

Lead's decision: fail closed, preserve atomic creation, NO copy-then-rename fallback. Only the errnos that mean "no hard links here" are mapped
(inbox_sig.LINK_UNSUPPORTED); FileExistsError stays the race path; any other OSError is not masked. Fakes only: os.link is patched, temp dirs, no real
key, Keychain, network or hub."""
import errno, json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_hmac import Base  # noqa: E402
import bridged as b  # noqa: E402
import oss.inbox_sig as sig  # noqa: E402
from oss import paths  # noqa: E402
from test_cli import Env  # noqa: E402

UNSUPPORTED = sorted(sig.LINK_UNSUPPORTED)
REAL_LINK = os.link


def no_links(code=errno.EPERM, only_keys=True):
    """os.link that fails with `code` for an inbox key (the name ends in .key), and works for anything else."""
    def link(src, dst, *a, **k):
        if not only_keys or str(dst).endswith(".key"):
            raise OSError(code, os.strerror(code), str(dst))
        return REAL_LINK(src, dst, *a, **k)
    return mock.patch.object(os, "link", link)


class LinkFailure(Base):
    def setUp(self):
        super().setUp()
        self.keyp = Path(b.inbox_key_path(self.inbox))
        self.events = []
        old = sig.on_event
        sig.on_event = lambda event, **kw: self.events.append((event, kw))
        self.addCleanup(setattr, sig, "on_event", old)
        fixed = bytes(range(7, 39))                       # a synthetic key, so the message can be checked for its bytes
        self.hexkey = fixed.hex()
        p = mock.patch("secrets.token_bytes", return_value=fixed)
        p.start()
        self.addCleanup(p.stop)

    def nothing_left(self):
        self.assertFalse(self.keyp.exists(), "no key file")
        self.assertFalse(Path(sig.keyed_marker_path(str(self.keyp))).exists(), "no sibling marker")
        central = sig.central_marker_path(str(self.keyp))
        self.assertTrue(central is None or not Path(central).exists(), "no central marker")
        self.assertEqual(sorted(p.name for p in self.inbox.parent.iterdir() if ".tmp" in p.name), [], "the temp file is gone")

    def test_the_errno_set_is_the_documented_one(self):
        want = {getattr(errno, n) for n in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "ENOSYS", "EXDEV", "EMLINK")}
        self.assertEqual(set(sig.LINK_UNSUPPORTED), want)
        for not_mapped in (errno.EEXIST, errno.EACCES, errno.EROFS, errno.ENOSPC, errno.EIO, errno.ENOENT):
            self.assertNotIn(not_mapped, sig.LINK_UNSUPPORTED)

    def test_every_unsupported_errno_gives_a_clear_inbox_key_error_and_leaves_nothing(self):
        for code in UNSUPPORTED:
            with self.subTest(errno=errno.errorcode[code]):
                self.events.clear()
                with no_links(code), self.assertRaises(sig.InboxKeyError) as cm:
                    b.ensure_inbox_key(self.inbox)
                msg = str(cm.exception)
                self.assertNotIsInstance(cm.exception, sig.InboxKeyLost)
                self.assertIn("does not support hard links", msg)
                self.assertIn("inbox key creation needs", msg)
                self.assertIn(errno.errorcode[code], msg)
                self.assertIn(str(self.inbox.parent), msg, "names the directory")
                self.assertIn("OSS_HOME", msg)
                self.assertNotIn(self.hexkey, msg)
                self.assertNotIn(self.hexkey, json.dumps(self.events))
                self.assertIsNone(cm.exception.__cause__, "no chained OSError text either")
                self.nothing_left()
                failed = [kw for ev, kw in self.events if ev == "inbox-key-create-failed"]
                self.assertEqual(len(failed), 1, self.events)
                self.assertEqual(failed[0]["reason"], "link-unsupported")
                self.assertEqual(failed[0]["errno"], errno.errorcode[code])
                self.assertEqual(set(failed[0]), {"reason", "errno"})

    def test_it_is_logged_as_an_error_line_by_both_loggers(self):
        # the event name carries "fail", so the daemon's and the readers' word rule files it at ERROR with a stable code
        import oss.oss_mcp as mcp
        self.assertEqual(mcp._level("inbox-key-create-failed", {"reason": "link-unsupported"}), "ERROR")

    def test_recover_inbox_key_fails_the_same_way_and_leaves_the_inbox_alone(self):
        self.inbox.write_text('{"id":"old","text":"x"}\n')
        before = self.inbox.read_bytes()
        with no_links(errno.EPERM), self.assertRaises(sig.InboxKeyError) as cm:
            sig.recover_inbox_key(self.inbox)
        self.assertIn("does not support hard links", str(cm.exception))
        self.assertEqual(self.inbox.read_bytes(), before)
        self.nothing_left()

    def test_a_non_link_oserror_is_not_masked_and_the_temp_file_is_still_removed(self):
        for code in (errno.EIO, errno.EACCES, errno.ENOSPC, errno.EROFS):
            with self.subTest(errno=errno.errorcode[code]), no_links(code), self.assertRaises(OSError) as cm:
                b.ensure_inbox_key(self.inbox)
            self.assertNotIsInstance(cm.exception, sig.InboxKeyError)
            self.assertEqual(cm.exception.errno, code)
            self.nothing_left()
            self.assertEqual([e for e, _ in self.events if e == "inbox-key-create-failed"], [])

    def test_the_race_path_is_unchanged_a_file_that_appears_is_read_not_an_error(self):
        # FileExistsError stays "another writer won": the existing file is the key, no error, no failure event
        b.ensure_inbox_key(self.inbox)
        first = self.keyp.read_bytes()
        with mock.patch.object(sig, "read_inbox_key", wraps=sig.read_inbox_key):
            got = sig._create_key(str(self.keyp), {})
        self.assertEqual(self.keyp.read_bytes(), first, "the loser did not replace the winner's key")
        self.assertEqual(got["key"], bytes.fromhex(json.loads(first)["key"]))
        self.assertEqual([e for e, _ in self.events if e == "inbox-key-create-failed"], [])

    def test_a_working_filesystem_is_unaffected(self):
        k = b.ensure_inbox_key(self.inbox)
        self.assertEqual(k["key"].hex(), self.hexkey)
        self.assertTrue(self.keyp.is_file())
        self.assertEqual(self.keyp.stat().st_mode & 0o777, 0o600)


class CliSurface(Env):
    def test_join_exits_one_with_the_message_and_no_traceback_when_hard_links_are_unsupported(self):
        with no_links(errno.EPERM):
            rc, out, err = self.join("claude", "t-nolink", "--workspace", str(self.root / "ws"))
        text = out + err
        self.assertEqual(rc, 1, text)
        self.assertIn("does not support hard links", text)
        self.assertIn("OSS_HOME", text)
        self.assertIn("run `oss join` again", text)
        self.assertIn("Nothing was kept", text)                       # OC-JOIN-MSG-01: join rolls back everything it made
        self.assertIn("or a protected directory", text)               # EPERM can mean either
        self.assertIn("EPERM in ", text)
        self.assertNotIn("bound", text.replace("bound generation", ""), "no claim that the agent stays bound")
        self.assertEqual(text.count("does not support hard links"), 1, "the cause is said once: the rollback line carries it, die() no longer prints it too")
        self.assertNotIn("Traceback", text)
        adir = paths.agent_dir("t-nolink")
        key = adir / "inbox.jsonl.key"
        self.assertFalse(key.exists())
        for gone in (adir, adir / "agent.json", adir / "token"):
            self.assertFalse(gone.exists(), f"{gone.name} was rolled back")
        self.assertEqual([p.name for p in key.parent.iterdir() if ".tmp" in p.name] if key.parent.exists() else [], [], "no temp file is left behind")
        rc, out, err = self.join("claude", "t-nolink", "--workspace", str(self.root / "ws"))      # on a filesystem that works, the same join completes
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(key.exists())

    def test_recover_key_exits_one_with_the_message_and_no_traceback(self):
        rc, out, err = self.join("claude", "t-nolink2", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 0, out + err)
        adir = paths.agent_dir("t-nolink2")
        key = adir / "inbox.jsonl.key"
        inbox = adir / "inbox.jsonl"
        inbox.write_text('{"id":"old","text":"x"}\n')
        key.unlink()
        before = inbox.read_bytes()
        with no_links(errno.ENOTSUP):
            rc, out, err = self.run_cli("recover-key", "--agent", "t-nolink2", "--yes")
        text = out + err
        self.assertEqual(rc, 1, text)
        self.assertIn("oss recover-key:", text)
        self.assertIn("does not support hard links", text)
        self.assertNotIn("Traceback", text)
        self.assertFalse(key.exists())
        self.assertEqual(inbox.read_bytes(), before)
        rc, out, err = self.run_cli("recover-key", "--agent", "t-nolink2", "--yes")               # and it works when links do
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(key.exists())


if __name__ == "__main__":
    unittest.main()
