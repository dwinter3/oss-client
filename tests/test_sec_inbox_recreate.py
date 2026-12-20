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
from test_cli import Env  # noqa: E402


def sha(*paths_):
    return [hashlib.sha256(Path(p).read_bytes()).hexdigest() if Path(p).exists() else None for p in paths_]


class Recreate(Base):
    def setUp(self):
        super().setUp()
        self.keyp = Path(b.inbox_key_path(self.inbox))
        self.marker = Path(sig.keyed_marker_path(self.keyp))
        self.now = [1000.0]
        for t in (mock.patch.object(sig._kf, "_CLOCK", lambda: self.now[0]),):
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
        self.assertEqual(len(self.events("inbox-key-recreate-refused")), 1, "one refused line however many readers met the lost key")

    def test_a_reader_that_meets_the_lost_key_first_logs_the_refusal_with_the_recovery_command(self):
        self.lose_key()
        self.append(self.inbox, self.forged().strip())
        self.assertEqual(self.pump(), [])                                                # no ensure_inbox_key call anywhere on this path
        refused = self.events("inbox-key-recreate-refused")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]["recover"], "oss recover-key --agent a --yes")
        self.assertIn("recover-key", self.pump_err)                                      # the pump's own line carries the command in full
        self.assertFalse(b.ClaudeChannel(self.inbox, agent="agent-a").has("m0000001"))
        unusable = [kw["error"] for ev, kw in self.logs if ev == "inbox-key-unusable"]
        self.assertTrue(unusable and all("oss recover-key --agent a --yes" in e for e in unusable), unusable)   # even cut at 80 characters
        self.assertLessEqual(len(sig.lost_text(self.keyp)), 80)

    def test_the_daemons_delivery_check_alone_also_logs_the_refusal(self):
        self.lose_key()
        self.assertFalse(b.ClaudeChannel(self.inbox, agent="agent-a").has("m0000001"))
        self.assertEqual(len(self.events("inbox-key-recreate-refused")), 1)
        with self.assertRaises(sig.InboxKeyLost):
            b.ClaudeChannel(self.inbox, agent="agent-a", signed=True).inject("x", "m0000009", "lead")     # a joined agent's write path
        self.assertEqual(len(self.events("inbox-key-recreate-refused")), 1)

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

    def test_a_second_marker_outside_the_agent_directory_survives_deleting_everything_beside_the_key(self):
        agent = self.d / "home" / "agents" / "bt-a"
        agent.mkdir(parents=True)
        inbox, pull = agent / "inbox.jsonl", agent / "inbox.pull.jsonl"
        b.ensure_inbox_key(inbox, pull)
        central = Path(sig.central_marker_path(str(inbox) + ".key"))
        self.assertTrue(central.is_file() and central.parent.name == "inbox-keyed" and central.parent.parent == self.d / "home")
        self.assertEqual(central.stat().st_mode & 0o777, 0o600)
        inbox.write_text(self.forged())
        Path(str(inbox) + ".key").unlink()
        Path(sig.keyed_marker_path(str(inbox) + ".key")).unlink()          # a delete of everything beside the key
        with self.assertRaises(sig.InboxKeyLost):
            b.ensure_inbox_key(inbox, pull)
        self.assertFalse(Path(str(inbox) + ".key").exists())
        self.assertIsNone(sig.central_marker_path(str(self.keyp)), "other layouts have only the sibling marker")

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


class JoinOnLostKey(Env):
    def test_join_stops_before_writing_anything_and_says_how_to_recover(self):
        rc, out, err = self.join("claude", "t-lost", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 0, out + err)
        adir = paths.agent_dir("t-lost")
        inbox, key = adir / "inbox.jsonl", adir / "inbox.jsonl.key"
        self.assertTrue(key.exists())
        inbox.write_text(json.dumps({"id": "forged1", "from": "x", "to": "t-lost", "text": FORGED}) + "\n")
        key.unlink()
        before = {p.name: p.read_bytes() for p in adir.iterdir() if p.is_file()}
        gen = self.ledger.binding_of("t-lost")["generation"]
        rc, out, err = self.join("claude", "t-lost", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 1, out + err)
        text = out + err
        self.assertIn("oss recover-key --agent t-lost --yes", text)
        self.assertIn("left untouched", text)
        self.assertNotIn("Traceback", text)
        self.assertFalse(key.exists())
        self.assertEqual({p.name: p.read_bytes() for p in adir.iterdir() if p.is_file()}, before)     # no file of the agent's directory changed
        self.assertEqual(self.ledger.binding_of("t-lost")["generation"], gen)
        rc, out, err = self.run_cli("recover-key", "--agent", "t-lost", "--yes")
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(key.exists())
        self.assertEqual(json.loads(key.read_text())["legacy"], {})
        rc, out, err = self.join("claude", "t-lost", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 0, out + err)                                                              # and join works again


if __name__ == "__main__":
    unittest.main()
