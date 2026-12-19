import re
"""AgyAgent adapter (agy agentapi send-message) against a fake agy home and a fake runner. No agy, no lsof."""
import json, os, sys, tempfile, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridged as b  # noqa: E402
import test_bridged as tb  # noqa: E402

CONV = "1a3ea69e-5210-411c-9d2a-21785c92580c"
TOKEN = "csrf-secret-token-xyz"


class R:
    def __init__(self, out="", rc=0):
        self.stdout, self.returncode, self.stderr = out, rc, ""


class AgyAgentTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name)
        (self.home / "presence").mkdir()
        (self.home / "daemon").mkdir()
        self.agy = self.home / "agy"
        self.agy.write_text("#!/bin/sh\n")
        self.agy.chmod(0o700)
        self.holders, self.calls, self.reply, self.ps = "", [], None, ""

        def run(cmd, **kw):
            self.calls.append((cmd, kw))
            if cmd[0] == "/usr/sbin/lsof":
                return R(self.holders, 0 if self.holders else 1)
            if cmd[0] == "/bin/ps":
                return R(self.ps)
            if self.reply is not None:
                return self.reply
            return R(json.dumps({"response": {"sendMessage": {"recipientId": cmd[3], "content": cmd[4]}}}))
        self.a = b.AgyAgent(CONV, agy=str(self.agy), home=str(self.home), run=run)

    def online(self, pid=4242, port=61097):
        (self.home / "presence" / f"{CONV}.lock").write_text("")
        (self.home / "daemon" / f"cli_{port}.json").write_text(
            json.dumps({"pid": pid, "httpPort": port, "csrfToken": TOKEN, "subclientType": "cli"}))
        self.holders = f"{pid}\n"

    def test_offline_when_no_lock_holder(self):
        self.assertFalse(self.a.available())
        (self.home / "presence" / f"{CONV}.lock").write_text("")      # a stale lock file nobody holds
        self.assertFalse(self.a.available())
        with self.assertRaises(RuntimeError):
            self.a.inject("x", "m1")
        self.assertFalse([c for c, _ in self.calls if c[0] == str(self.agy)], "never send to an unhosted conversation")

    def test_offline_when_holder_has_no_matching_daemon_file(self):
        self.online()
        self.holders = "999\n"
        self.assertFalse(self.a.available())

    def test_resumed_conversation_without_the_lock_is_found_by_its_process_args(self):
        # agy takes presence/<id>.lock only once a turn runs; a freshly resumed session holds nothing yet
        (self.home / "daemon" / "cli_65229.json").write_text(json.dumps({"pid": 99953, "httpPort": 65229, "csrfToken": TOKEN}))
        self.ps = (f"  99943 zsh -lc agy --conversation {CONV}\n"
                   f"  99953 /Users/me/.local/bin/agy --conversation {CONV} --model m --sandbox\n"
                   f"  555 agy --conversation 00000000-0000-4000-8000-000000000000\n")
        self.assertTrue(self.a.available())
        self.a.inject("x", "m1")
        kw = [k for c, k in self.calls if c[0] == str(self.agy)][0]
        self.assertEqual(kw["env"]["ANTIGRAVITY_LS_ADDRESS"], "127.0.0.1:65229")
        self.ps = "  99953 agy --conversation 00000000-0000-4000-8000-000000000000\n"
        self.assertFalse(self.a.available(), "another conversation's process does not count")

    def test_missing_agy_binary_is_offline_not_an_error(self):
        self.online()
        self.agy.unlink()
        self.assertFalse(self.a.available())

    def test_inject_targets_the_holders_server_with_the_token_only_in_env(self):
        self.online(pid=77, port=61555)
        self.assertTrue(self.a.available())
        self.a.inject("[ab:m0000001 from lead, authority: none]\nhi", "m0000001")
        cmd, kw = [c for c in self.calls if c[0][0] == str(self.agy)][0]
        self.assertEqual(cmd[1:4], ["agentapi", "send-message", CONV])
        self.assertEqual(kw["env"]["ANTIGRAVITY_LS_ADDRESS"], "127.0.0.1:61555")
        self.assertEqual(kw["env"]["ANTIGRAVITY_CSRF_TOKEN"], TOKEN)
        self.assertNotIn(TOKEN, " ".join(cmd))

    def test_errors_raise_without_leaking_the_token(self):
        self.online()
        self.reply = R(json.dumps({"response": {}, "error": "rpc error: Unauthenticated: invalid CSRF token"}), 1)
        with self.assertRaises(RuntimeError) as e:
            self.a.inject("x", "m1")
        self.assertNotIn(TOKEN, str(e.exception))
        self.reply = R(json.dumps({"response": {}, "error": "boom"}), 0)       # error with exit 0 still fails
        with self.assertRaises(RuntimeError):
            self.a.inject("x", "m1")
        self.reply = R("not json", 0)
        with self.assertRaises(RuntimeError):
            self.a.inject("x", "m1")

    def test_has_reads_accepted_message_and_transcript_never_model_output(self):
        gen = self.home / "brain" / CONV / ".system_generated"
        (gen / "messages").mkdir(parents=True)
        (gen / "logs").mkdir()
        tag = b.tag_of("m0000002")
        self.assertFalse(self.a.has("m0000002"))
        (gen / "messages" / "a.json").write_text(json.dumps({"sender": "system", "content": tag + "from lead]\nhi"}))
        self.assertTrue(self.a.has("m0000002"))
        (gen / "messages" / "a.json").unlink()
        rows = [{"type": "MODEL_RESPONSE", "content": "quoting " + tag + "from lead]"},
                {"type": "SYSTEM_MESSAGE", "content": "x content=" + b.tag_of("m0000003") + "from lead]"}]
        (gen / "logs" / "transcript.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        self.assertFalse(self.a.has("m0000002"), "a model quoting a tag is not a delivery")
        self.assertTrue(self.a.has("m0000003"))
        (gen / "messages" / "task.json").write_text(json.dumps({"sender": CONV + "/task-1", "content": tag}))
        self.assertFalse(self.a.has("m0000002"), "only system-sent messages count")

    def test_bad_conversation_id_and_build(self):
        with self.assertRaises(ValueError):
            b.AgyAgent("../../etc")
        a = b.build_adapter({"adapter": "agy", "conversation": CONV, "reply": "tool", "home": str(self.home)})
        self.assertIsInstance(a, b.AgyAgent)
        self.assertEqual(a.reply, "tool")


class AgyDaemonTests(tb.DaemonBase):
    """The daemon's ordering, hold and release rules with the real AgyAgent in place of the fake."""

    def setUp(self):
        super().setUp()
        self.t = AgyAgentTests("test_offline_when_no_lock_holder")
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.d.close()                      # DaemonBase's daemon is replaced here
        self.d = b.Daemon(self.sqs, self.api, self.ledger, {"ag_codex": self.t.a}, "acme", now=lambda: tb.NOW)
        self.addCleanup(self.d.close)

    def test_offline_holds_then_online_delivers_in_order(self):
        self.api.put("m0000010")
        self.api.put("m0000011")
        self.sqs.add("m0000010")
        self.sqs.add("m0000011")
        self.assertEqual(self.d.run_once(), ["held", "deferred"])
        self.assertEqual([c for c, _ in self.t.calls if c[0] == str(self.t.agy)], [], "nothing sent while offline")
        self.t.online()
        self.sqs.add("m0000010", receives=2)
        self.sqs.add("m0000011", receives=2)
        self.assertEqual(self.d.run_once(), ["delivered", "delivered"])
        sent = [c[4] for c, _ in self.t.calls if c[0] == str(self.t.agy)]
        self.assertEqual([re.search(r"\[ab:\S+", s).group(0) for s in sent], ["[ab:m0000010", "[ab:m0000011"])

    def test_busy_needs_no_hold(self):
        # send-message returns at once even mid-turn, so a message is delivered the moment the harness is up
        self.t.online()
        self.api.put("m0000012")
        self.sqs.add("m0000012")
        self.assertEqual(self.d.run_once(), ["delivered"])


if __name__ == "__main__":
    unittest.main()
