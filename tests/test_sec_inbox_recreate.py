"""SEC-INBOX-RECREATE-01: a deleted inbox key is not re-created on top of a nonempty inbox, and the only way back is `oss recover-key --agent NAME --yes`.

Lead's rule: refuse automatic key recreation on a nonempty inbox, preserve it untouched, require explicit logged recovery; never silently trust existing lines.
Evidence that a key existed (what an attacker deleting only the key file cannot remove): the `<inbox>.keyed` marker, and any record with a "mac" in the inbox or
pull inbox. Fakes only: temp dirs, an injectable clock, no real key, Keychain, network or hub."""
import argparse, contextlib, hashlib, io, json, os, sys, threading, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_hmac import FORGED, Base  # noqa: E402
import bridged as b  # noqa: E402
import oss.inbox_sig as sig  # noqa: E402
from oss import cli, paths  # noqa: E402


def sha(*paths_):
    return [hashlib.sha256(Path(p).read_bytes()).hexdigest() if Path(p).exists() else None for p in paths_]


class Recreate(Base):
    def setUp(self):
        super().setUp()
        self.keyp = Path(b.inbox_key_path(self.inbox))
        self.marker = Path(sig.keyed_marker_path(self.keyp))
        self.now = [1000.0]
        for t in (mock.patch.object(sig, "_CLOCK", lambda: self.now[0]),):
            t.start()
            self.addCleanup(t.stop)
        sig._REFUSED_AT.clear()
        old = sig.on_event
        sig.on_event = lambda event, **kw: self.logs.append((event, kw))     # the shared signer's event hook, whichever module installed it last
        self.addCleanup(setattr, sig, "on_event", old)

    def forged(self, rid="f1"):
        return json.dumps({"id": rid, "from": "x", "to": "agent-a", "text": FORGED}) + "\n"

    def events(self, name):
        return [kw for ev, kw in self.logs if ev == name]

    def lose_key(self):
        """A key was made and used (one signed line each in the inbox and the pull inbox), then the key file is deleted; the marker stays."""
        self.chan().inject("hello", "m0000001", "lead")
        self.append(self.pull, b.ClaudeChannel(self.inbox, agent="agent-a")._record("m0000002", "pulled", "lead"))
        self.keyp.unlink()

    # ---- first creation is unchanged
    def test_first_creation_still_migrates_the_existing_lines_as_legacy_and_writes_the_marker(self):
        self.inbox.write_text(self.forged("old"))
        self.assertFalse(self.marker.exists())
        got = b.ensure_inbox_key(self.inbox)
        self.assertEqual(got["legacy"]["inbox"][1], self.inbox.stat().st_size)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.events("inbox-key-recreate-refused") + self.events("inbox-key-recreated"), [])

    # ---- re-creation on a nonempty inbox
    def test_a_deleted_key_with_forged_lines_appended_creates_no_key_and_touches_nothing(self):
        self.lose_key()
        self.append(self.inbox, self.forged().strip())
        before = sha(self.inbox, self.pull)
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(self.inbox)
        self.assertFalse(self.keyp.exists())
        self.assertEqual(sha(self.inbox, self.pull), before)
        refused = self.events("inbox-key-recreate-refused")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]["agent"], "a")
        self.assertIn("oss recover-key --agent a --yes", refused[0]["recover"])
        self.assertNotIn("key", " ".join(refused[0]))

    def test_the_refusal_line_is_rate_limited(self):
        self.lose_key()
        for _ in range(5):
            with self.assertRaises(sig.InboxKeyLost):
                b.ensure_inbox_key(self.inbox)
        self.assertEqual(len(self.events("inbox-key-recreate-refused")), 1)
        self.now[0] += 61
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(self.inbox)
        self.assertEqual(len(self.events("inbox-key-recreate-refused")), 2)

    def test_every_reader_delivers_nothing_after_the_key_is_deleted_and_lines_are_appended(self):
        self.lose_key()
        self.append(self.inbox, self.forged("forged-a").strip())
        self.append(self.pull, self.forged("forged-b").strip())
        before = sha(self.inbox, self.pull)
        self.assertEqual(self.pump(), [])                                              # the channel pump
        with self.assertRaises(sig.InboxKeyError):                                      # the pull reader reads and marks nothing
            self.pulls()
        self.mcp_inbox = {"CHANNEL_INBOX": str(self.inbox), "INBOX_MODE": "pull"}
        with mock.patch.multiple(self.mcp, **self.mcp_inbox):
            for args in ({"id": "forged-b"}, {"id": "m0000001"}, {}):                    # oss_inbox: by id, a signed id, and the list
                err, text = self.mcp.inbox_tool(args)
                self.assertNotIn(FORGED, text)
                self.assertNotIn("hello", text)
        self.assertFalse(b.ClaudeChannel(self.inbox, agent="agent-a").has("forged-a"))   # the daemon's delivery check
        self.assertFalse(b.ClaudeChannel(self.inbox, agent="agent-a").has("m0000001"))
        with self.assertRaises(sig.InboxKeyLost):
            self.mcp.find_message(str(self.inbox), "forged-a")
        self.assertFalse(self.keyp.exists())
        self.assertEqual(sha(self.inbox, self.pull), before)

    def test_the_same_with_only_signed_lines_present(self):
        self.lose_key()
        before = sha(self.inbox, self.pull)
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(self.inbox)
        self.assertEqual(self.pump(), [])
        with self.assertRaises(sig.InboxKeyError):
            self.pulls()
        self.assertFalse(self.keyp.exists())
        self.assertEqual(sha(self.inbox, self.pull), before)

    def test_signed_lines_alone_are_evidence_when_the_marker_is_gone_too(self):
        self.lose_key()
        self.marker.unlink()
        before = sha(self.inbox, self.pull)
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(self.inbox)
        self.assertFalse(self.keyp.exists())
        self.assertEqual(sha(self.inbox, self.pull), before)

    def test_a_pull_inbox_alone_counts_as_nonempty(self):
        self.chan().inject("hello", "m0000001", "lead")
        self.keyp.unlink()
        self.inbox.write_text("")
        self.pull.write_text(self.forged())
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(self.inbox)
        self.assertFalse(self.keyp.exists())

    # ---- re-creation on an empty inbox
    def test_an_empty_inbox_gets_a_new_key_with_no_legacy_and_the_event_is_logged(self):
        b.ensure_inbox_key(self.inbox)
        self.keyp.unlink()
        self.assertTrue(self.marker.exists())
        got = b.ensure_inbox_key(self.inbox)
        self.assertEqual(got["legacy"], {})
        self.assertEqual(json.loads(self.keyp.read_text())["legacy"], {})
        self.assertEqual(len(self.events("inbox-key-recreated")), 1)
        self.assertEqual(self.events("inbox-key-recreate-refused"), [])

    def test_an_existing_key_from_before_the_marker_gets_one_on_first_read_and_its_deletion_is_noticed(self):
        b.ensure_inbox_key(self.inbox)
        self.marker.unlink()
        sig.read_inbox_key(str(self.keyp))
        self.assertTrue(self.marker.exists())
        self.inbox.write_text(self.forged())
        self.keyp.unlink()
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(self.inbox)

    def test_a_race_between_creators_resolves_through_o_excl_and_nobody_reads_a_half_written_key(self):
        for round_ in range(15):                      # the loser used to be able to read the winner's file before its bytes were written
            for f in (self.keyp, self.marker):
                f.unlink(missing_ok=True)
            keys, errs = [], []
            gate = threading.Barrier(8)

            def go():
                gate.wait()
                try:
                    keys.append(b.ensure_inbox_key(self.inbox)["key"])
                except Exception as e:  # noqa: BLE001
                    errs.append(e)
            ts = [threading.Thread(target=go) for _ in range(8)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(errs, [], round_)
            self.assertEqual(len(set(keys)), 1, round_)
            self.assertEqual(bytes.fromhex(json.loads(self.keyp.read_text())["key"]), keys[0])
            self.assertEqual([p.name for p in self.keyp.parent.iterdir() if p.name.endswith(".tmp")], [])

    # ---- explicit recovery
    def test_recover_makes_a_new_key_that_trusts_no_old_line_and_leaves_the_inbox_bytes_alone(self):
        self.lose_key()
        self.append(self.inbox, self.forged("forged-a").strip())
        before = {p: Path(p).read_bytes() for p in (self.inbox, self.pull)}
        got = sig.recover_inbox_key(str(self.inbox))
        self.assertEqual(got["legacy"], {})
        self.assertEqual(json.loads(self.keyp.read_text())["legacy"], {})
        self.assertEqual(self.keyp.stat().st_mode & 0o777, 0o600)
        self.assertEqual({p: Path(p).read_bytes() for p in (self.inbox, self.pull)}, before)
        ev = self.events("inbox-key-recovered")
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["agent"], ev[0]["inbox_bytes"], ev[0]["pull_bytes"]), ("a", len(before[self.inbox]), len(before[self.pull])))
        k = sig.read_inbox_key(str(self.keyp))
        for rec in (json.loads(x) for x in before[self.inbox].decode().splitlines() + before[self.pull].decode().splitlines()):
            end = 10 ** 6
            self.assertIn(sig.reject_reason(k["key"], k["legacy"], "inbox", "agent-a", rec, self.inbox.stat().st_ino, end, str(self.inbox), self.inbox.stat().st_size, str(self.keyp)),
                          ("unsigned", "bad-mac"))
        self.assertEqual(self.pump(), [])                                               # old lines: none delivered
        self.chan().inject("fresh after recovery", "m0000003", "lead")
        self.assertEqual([m for m in self.pump(inbox=self.inbox) if "fresh after recovery" in m], ["fresh after recovery"])
        self.assertEqual(self.inbox.read_bytes()[:len(before[self.inbox])], before[self.inbox])   # old bytes are still the prefix

    def test_recover_with_a_usable_key_refuses_and_with_a_corrupt_key_replaces_it(self):
        b.ensure_inbox_key(self.inbox)
        with self.assertRaises(sig.InboxKeyError):
            sig.recover_inbox_key(str(self.inbox))
        self.keyp.write_text("garbage")
        os.chmod(self.keyp, 0o600)
        self.assertEqual(sig.recover_inbox_key(str(self.inbox))["legacy"], {})
        self.assertEqual(len(bytes.fromhex(json.loads(self.keyp.read_text())["key"])), 32)

    def test_the_command_needs_the_confirmation_flag_and_never_prompts(self):
        self.lose_key()
        with contextlib.redirect_stderr(io.StringIO()) as err, mock.patch("builtins.input", side_effect=AssertionError("prompted")):
            with self.assertRaises(SystemExit) as cm:
                cli.cmd_recover_key(argparse.Namespace(agent="a", yes=False))
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("--yes", err.getvalue())
        self.assertFalse(self.keyp.exists())

    def test_the_command_recovers_through_the_real_parser_and_prints_sizes_and_no_key(self):
        self.lose_key()
        agents = self.d
        with mock.patch.object(paths, "agent_dir", lambda n: agents / n), mock.patch.object(cli, "load_agent", lambda n: ({"name": n}, [])):
            (agents / "a").mkdir(exist_ok=True)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["recover-key", "--agent", "a", "--yes"])
        self.assertEqual(rc, 0)
        self.assertTrue(self.keyp.exists())
        key_hex = json.loads(self.keyp.read_text())["key"]
        self.assertNotIn(key_hex, out.getvalue())
        self.assertIn("no existing line is trusted", out.getvalue())
        self.assertIn(str(self.inbox.stat().st_size) + " bytes", out.getvalue())

    def test_join_on_a_lost_key_with_a_nonempty_inbox_is_refused_too(self):
        self.lose_key()
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(self.inbox)       # the call `oss join` makes (cli.py)


if __name__ == "__main__":
    unittest.main()
