"""SEC-DAEMON-HOLD-RECOVER-01: signed delivery to an agent whose inbox key is unusable is HELD, not failed. Before, inject() refused, the daemon's inject-failed path
counted an attempt each time (MAX_ATTEMPTS = 5, RETRY_S apart) and then sent the hub a "dead" receipt, so an operator who ran `oss recover-key` a minute later had
already lost the message. Now the refusal is detected as its own outcome (ClaudeChannel.key_hold_reason, from classify_key / keyless_reason: never message text) and the
message waits: ledger state `held-key:<reason>`, attempts unchanged, no dead receipt, one `inbox-key-hold` log line, the ORIGINAL expires_at still ends it, HOLD_S re-check,
one delivery after `oss recover-key`. Unsigned legacy delivery and every other inject failure are unchanged. Fakes only: fake SQS/api, temp dirs, synthetic keys,
a patched clock; no network, Keychain or hub."""
import datetime, json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_hmac import Base  # noqa: E402
from test_bridged import FakeSqs, FakeApi, NOW  # noqa: E402
from test_cli import Env  # noqa: E402
from oss import paths  # noqa: E402
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()


class HoldBase(Base):
    signed = True

    def setUp(self):
        super().setUp()
        self.clock = [NOW]
        self.sqs, self.api = FakeSqs(), FakeApi()
        self.keyp = Path(str(self.inbox) + ".key")
        self.start_daemon()
        b.ensure_inbox_key(self.inbox)
        self.signed_line = self.chan(signed=True)._record("m-old", "earlier", "lead")      # a signed history: the key's removal is then a LOSS, not a fresh start
        with open(self.inbox, "a") as fh:
            fh.write(json.dumps(self.signed_line) + "\n")

    def start_daemon(self):
        """A new process on the same ledger file (the first call is the first start)."""
        old = getattr(self, "ledger", None)
        if old:
            old.close()
            self.d.close()
        self.ledger = b.Ledger(Path(self.tmp.name) / "l.db")
        self.ad = self.chan(signed=self.signed, delivery="channel")
        self.ad.available = lambda: True
        self.d = b.Daemon(self.sqs, self.api, self.ledger, {"ag_codex": self.ad}, "acme", now=lambda: self.clock[0], names={"ag_codex": "agent-a"})
        self.addCleanup(self.ledger.close)
        self.addCleanup(self.d.close)
        self.injected = []
        real = self.ad.inject

        def counting(text, msg_id, sender=""):
            self.injected.append(msg_id)
            return real(text, msg_id, sender)
        self.ad.inject = counting

    def lose_key(self, marker=False):
        self.keyp.unlink()
        for m in (sig.keyed_marker_path(str(self.keyp)), sig.central_marker_path(str(self.keyp))):
            if m:
                Path(m).unlink(missing_ok=True)
        if marker:
            sig._write_marker(str(self.keyp))

    def recover(self):
        b.recover_inbox_key(self.inbox)

    def put(self, mid="m-1", expires=None):
        self.api.put(mid, expires=expires or iso(NOW + 3600))

    def poll(self, mid="m-1"):
        self.sqs.add(mid)
        return self.d.run_once()

    def events(self, name):
        return [kw for ev, kw in self.logs if ev == name]


class Recovery(HoldBase):
    def test_a_held_message_survives_many_polls_with_attempts_unchanged_then_is_delivered_once_after_recover_key(self):
        self.lose_key()
        self.put()
        for i in range(8):                                                   # more than MAX_ATTEMPTS polls
            self.clock[0] += b.HOLD_S
            self.assertEqual(self.poll(), ["held-key"], f"poll {i}")
        row = self.ledger.get("m-1")
        self.assertEqual(row, {"state": "held-key:missing", "attempts": 0})
        self.assertEqual(self.api.receipts, [], "no dead receipt, no receipt at all")
        self.assertEqual(self.injected, [])
        self.assertEqual(len(self.events("inbox-key-hold")), 1, "one log line for the hold, not one per poll")
        self.assertEqual(self.events("inbox-key-hold")[0], {"id": "m-1", "reason": "missing"})
        self.assertEqual({h for _, h in self.sqs.hidden}, {b.HOLD_S}, "re-checked on the existing HOLD_S cadence")
        self.assertNotIn("inject-failed", [e for e, _ in self.logs])
        self.recover()
        self.assertEqual(self.poll(), ["delivered"])
        self.assertEqual(self.injected, ["m-1"], "exactly one injection")
        self.assertEqual([r for r in self.api.receipts], [("m-1", "delivered")])
        ids = [json.loads(x)["id"] for x in Path(self.inbox).read_text().splitlines()]
        self.assertEqual(ids.count("m-1"), 1)
        self.assertEqual(len(self.events("inbox-key-resume")), 1)
        self.assertEqual(self.ledger.get("m-1")["state"], "done")

    def test_each_refusal_kind_holds_with_its_own_reason(self):
        self.lose_key(marker=True)
        self.put("m-lost")
        self.assertEqual(self.poll("m-lost"), ["held-key"])
        self.assertEqual(self.ledger.get("m-lost")["state"], "held-key:lost")
        self.recover()
        # an UNSIGNED adapter over an inbox that carries a signed record and has no key: reason "signed"
        self.signed = False
        self.start_daemon()
        self.lose_key()
        self.put("m-sig")
        self.assertEqual(self.poll("m-sig"), ["held-key"])
        self.assertEqual(self.ledger.get("m-sig")["state"], "held-key:signed")
        # a signed agent's key that does not read: reason "unusable"
        self.recover()
        self.signed = True
        self.start_daemon()
        os.chmod(self.keyp, 0o644)
        self.put("m-bad")
        self.assertEqual(self.poll("m-bad"), ["held-key"])
        self.assertEqual(self.ledger.get("m-bad")["state"], "held-key:unusable")
        for m in ("m-lost", "m-sig", "m-bad"):
            self.assertEqual(self.ledger.get(m)["attempts"], 0)
        self.assertEqual(self.api.receipts, [])

    def test_earlier_real_failures_still_count_after_the_hold(self):
        self.put()
        self.ad.inject = mock.Mock(side_effect=RuntimeError("adapter down"))
        self.assertEqual(self.poll(), ["inject-failed"])
        self.assertEqual(self.ledger.get("m-1")["attempts"], 1)
        self.lose_key()
        for _ in range(7):
            self.assertEqual(self.poll(), ["held-key"])
        self.assertEqual(self.ledger.get("m-1"), {"state": "held-key:missing", "attempts": 1}, "the held polls added nothing")
        self.recover()
        self.start_daemon()
        self.assertEqual(self.poll(), ["delivered"])
        self.assertEqual(self.injected, ["m-1"])


class Restart(HoldBase):
    def test_a_restart_while_held_keeps_it_held_from_the_ledger_and_resumes_once(self):
        self.lose_key()
        self.put()
        self.assertEqual(self.poll(), ["held-key"])
        self.logs.clear()
        self.start_daemon()                                                    # the daemon process restarts
        self.assertEqual(self.ledger.get("m-1")["state"], "held-key:missing")
        self.assertEqual(self.poll(), ["held-key"], "still held after the restart")
        self.assertEqual(self.events("inbox-key-hold"), [], "no second hold line for the same hold")
        self.assertEqual(self.api.receipts, [])
        self.recover()
        self.start_daemon()                                                    # and again after the recovery
        self.assertEqual(self.poll(), ["delivered"])
        self.assertEqual(self.injected, ["m-1"])
        self.start_daemon()
        self.assertEqual(self.poll(), ["already-done"], "a re-receive after the resume does not deliver again")
        self.assertEqual(self.injected, [])
        self.assertEqual([json.loads(x)["id"] for x in Path(self.inbox).read_text().splitlines()].count("m-1"), 1)


class Duplicates(HoldBase):
    def test_two_wakes_for_the_same_id_after_recovery_inject_once(self):
        self.lose_key()
        self.put()
        self.assertEqual(self.poll(), ["held-key"])
        self.recover()
        self.sqs.add("m-1")
        self.sqs.add("m-1")
        out = self.d.run_once()
        self.assertEqual(self.injected, ["m-1"], f"one injection for two wakes: {out}")
        self.assertEqual(sum(1 for x in Path(self.inbox).read_text().splitlines() if json.loads(x)["id"] == "m-1"), 1)
        self.assertEqual(self.poll(), ["already-done"], "and a later re-receive")
        self.assertEqual(self.injected, ["m-1"])

    def test_two_wakes_while_held_hold_both_and_log_once(self):
        self.lose_key()
        self.put()
        self.sqs.add("m-1")
        self.sqs.add("m-1")
        self.d.run_once()
        self.assertEqual(len(self.events("inbox-key-hold")), 1)
        self.assertEqual(self.injected, [])


class Expiry(HoldBase):
    def test_a_hold_past_the_original_expiry_is_expired_never_delivered_and_the_ttl_is_not_extended(self):
        self.lose_key()
        self.put(expires=iso(NOW + 1000))
        self.assertEqual(self.poll(), ["held-key"])
        self.clock[0] = NOW + 500
        self.assertEqual(self.poll(), ["held-key"], "inside the TTL it is still held")
        self.assertEqual(self.api.rows["m-1"]["expires_at"], iso(NOW + 1000), "the hold did not touch expires_at")
        self.clock[0] = NOW + 1001
        self.recover()                                                         # the key is back, but too late
        self.assertEqual(self.poll(), ["expired"])
        self.assertEqual(self.api.receipts, [("m-1", "expired")])
        self.assertEqual(self.injected, [])
        self.assertEqual(self.ledger.get("m-1")["state"], "dropped")

    def test_expiry_wins_while_the_key_is_still_unusable(self):
        self.lose_key()
        self.put(expires=iso(NOW + 100))
        self.assertEqual(self.poll(), ["held-key"])
        self.clock[0] = NOW + 101
        self.assertEqual(self.poll(), ["expired"])
        self.assertEqual(self.api.receipts, [("m-1", "expired")])


class Unchanged(HoldBase):
    def test_a_legacy_unsigned_inbox_with_no_signed_record_delivers_as_before(self):
        self.signed = False
        self.inbox.write_text("")                                              # no signed record anywhere
        self.pull.write_text("")
        self.keyp.unlink()
        for m in (sig.keyed_marker_path(str(self.keyp)), sig.central_marker_path(str(self.keyp))):
            if m:
                Path(m).unlink(missing_ok=True)
        self.start_daemon()
        self.assertIsNone(self.ad.key_hold_reason())
        self.put()
        self.assertEqual(self.poll(), ["delivered"])
        self.assertEqual(self.events("inbox-key-hold"), [])
        self.assertEqual(self.injected, ["m-1"])

    def test_a_non_key_inject_failure_still_dies_after_max_attempts(self):
        self.put()
        self.ad.inject = mock.Mock(side_effect=RuntimeError("adapter down"))
        outs = [self.poll() for _ in range(b.MAX_ATTEMPTS + 1)]
        self.assertEqual(outs, [["inject-failed"]] * b.MAX_ATTEMPTS + [["dead"]])
        self.assertEqual(self.api.receipts, [("m-1", "dead")])
        self.assertEqual(self.events("inbox-key-hold"), [])

    def test_a_key_that_goes_bad_between_the_check_and_the_write_is_held_without_counting(self):
        self.put()
        with mock.patch.object(self.ad, "key_hold_reason", return_value=None), mock.patch.object(self.ad, "_key", side_effect=sig.InboxKeyLost("x", "lost")):
            self.assertEqual(self.poll(), ["held-key"])
        self.assertEqual(self.ledger.get("m-1"), {"state": "held-key:lost", "attempts": 0})
        self.assertEqual(self.api.receipts, [])
        self.assertEqual(len(self.events("inbox-key-hold")), 1)


class Visibility(HoldBase):
    def test_the_log_and_status_carry_a_count_and_a_reason_and_no_path(self):
        self.lose_key()
        for m in ("m-1", "m-2"):
            self.put(m)
            self.poll(m)
        for ev, kw in self.logs:
            if ev.startswith("inbox-key"):
                self.assertNotIn(str(self.d), json.dumps(kw), "no path in a hold log line")
        self.assertEqual(sorted(k for k in self.events("inbox-key-hold")[0]), ["id", "reason"])
        self.assertEqual(self.ledger.held_key(), {"ag_codex": {"missing": 2}})
        st = b.admin_op(self.d, {"op": "status"})
        self.assertEqual(st["held_key"], {"agent-a": {"count": 2, "reason": "missing"}})
        self.assertNotIn(str(self.d_path()), json.dumps(st), "no path in the status answer")
        self.recover()
        self.poll("m-1")
        self.poll("m-2")
        self.assertEqual(b.admin_op(self.d, {"op": "status"})["held_key"], {}, "nothing held once delivered")

    def d_path(self):
        return self.inbox.parent



class StatusCli(Env):
    def snapshot(self, held):
        from oss import cli
        adir = paths.home() / "agents" / "sunny"
        adir.mkdir(parents=True)
        (adir / "agent.json").write_text(json.dumps({"name": "sunny", "harness": "claude", "scope": "user", "workspace": "/w", "socket": "/nope.sock"}))
        st = {"ok": True, "pkg": "1", "agents": ["sunny"], "up": ["sunny"]}
        if held is not None:
            st["held_key"] = held
        with mock.patch.object(cli, "ask", return_value=st):
            return cli._status_snapshot()[0]

    def test_oss_status_shows_the_held_count_and_reason_only_when_something_is_held(self):
        payload = self.snapshot({"sunny": {"count": 2, "reason": "lost"}})
        self.assertEqual(payload["agents"][0]["held_for_key"], {"count": 2, "reason": "lost"})
        rc, out, err = self.run_cli("status")
        self.assertEqual(rc, 0, out + err)

    def test_the_usual_status_output_is_unchanged_when_nothing_is_held(self):
        for held in (None, {}, {"sunny": {"count": 0, "reason": "lost"}}):
            with self.subTest(held=held):
                import shutil
                shutil.rmtree(paths.home() / "agents", ignore_errors=True)
                payload = self.snapshot(held)
                self.assertEqual(sorted(payload["agents"][0]), ["harness", "last_seen", "name", "state"])


if __name__ == "__main__":
    unittest.main()
