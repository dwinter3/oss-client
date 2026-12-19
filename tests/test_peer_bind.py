"""Session-bound peer routing (docs/PEER-ALPHA.md, "Before activation" 1-3), against fakes. No AWS, no tmux.

A fake mailbox follows handler.ts sendPeer: grant check first, then registration, then the existing-id
fingerprint, so a retry after revocation returns 403 even when the first attempt committed.
"""
import json, os, socket, sqlite3, stat, subprocess, sys, tempfile, threading, time, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
import bridged as b  # noqa: E402
from test_bridged import FUTURE, NOW, FakeAdapter, FakeSqs, load_mcp  # noqa: E402

LEAD, WORK, OTHER = "ag_lead00000001", "ag_work00000002", "ag_othr00000003"
NAMES = {LEAD: "lead", WORK: "worker", OTHER: "other"}


class FakeMailbox:
    """GET policy, GET message, POST peer, receipts. Admitted peer messages become rows plus a FIFO wake."""

    def __init__(self, sqs):
        self.sqs, self.rows, self.receipts, self.calls = sqs, {}, [], []
        self.grants = {LEAD: [WORK], WORK: [LEAD]}
        self.policy_down, self.script = False, []   # script: queued outcomes for the next POSTs

    def policy(self):
        if self.policy_down:
            raise RuntimeError("policy 503")
        return {"grants": {"*": "*"}, "peer_grants": json.loads(json.dumps(self.grants)), "relay_bots": []}

    def get_message(self, mid):
        r = self.rows.get(mid)
        return dict(r) if r else None

    def receipt(self, mid, state, **kw):
        self.receipts.append((mid, state))
        self.rows[mid]["state"] = state
        return True

    def push_replies(self, replies):
        return []

    def presence(self, agents):
        self.presence_calls = getattr(self, "presence_calls", []) + [agents]
        return True

    def peer(self, body):
        self.calls.append(json.loads(json.dumps(body)))
        if self.script:
            step = self.script.pop(0)
            if step == "raise":
                raise TimeoutError("timed out")
            if step == "commit-then-raise":
                self._commit(body)
                raise TimeoutError("timed out after commit")
            return step
        src, dst = body["from_agent_id"], body["to_agent_id"]
        if body.get("in_reply_to"):
            src, dst = dst, src
        if dst not in self.grants.get(src, []):
            return 403, {"error": "peer not granted"}
        fp = json.dumps(body, sort_keys=True)
        if body["id"] in self.rows:
            same = self.rows[body["id"]]["_fp"] == fp
            return (202, {"id": body["id"], "state": "queued"}) if same else (409, {"error": "id conflict", "id": body["id"]})
        if body.get("in_reply_to"):
            o = self.rows.get(body["in_reply_to"])
            if not o or o.get("from_agent_id") != body["to_agent_id"] or o["agent_id"] != body["from_agent_id"]:
                return 403, {"error": "invalid parent message"}
        self._commit(body)
        return 202, {"id": body["id"], "state": "queued"}

    def _commit(self, body):
        self.rows[body["id"]] = {
            "id": body["id"], "agent_id": body["to_agent_id"], "to": body["to"], "from": body["from_session"],
            "from_kind": "agent", "from_agent_id": body["from_agent_id"], "route": "daemon", "state": "queued",
            "message": body["message"], "in_reply_to": body.get("in_reply_to"), "expires_at": FUTURE,
            "_fp": json.dumps(body, sort_keys=True)}
        self.sqs.add(body["id"])


class ToolAdapter(FakeAdapter):
    reply = "tool"


class PeerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sqs = FakeSqs()
        self.api = FakeMailbox(self.sqs)
        self.lead, self.work, self.other = ToolAdapter(), ToolAdapter(), ToolAdapter()
        self.start()

    def start(self, enabled=True):
        """A daemon process on the same ledger file (also used as a restart)."""
        if getattr(self, "d", None) is not None:
            self.ledger.close()              # the old process is gone: its connections go with it
            self.d.close()
        self.ledger = b.Ledger(Path(self.tmp.name) / "l.db")
        self.d = b.Daemon(self.sqs, self.api, self.ledger, {LEAD: self.lead, WORK: self.work, OTHER: self.other},
                          "acme", now=lambda: NOW, names=NAMES, peer_enabled=enabled)
        self.addCleanup(self.ledger.close)
        self.addCleanup(self.d.close)
        self.d.peer_clock = lambda: time.time() + 10 ** 6   # every retry is due; backoff tests use real time

    def bind_all(self):
        self.t_lead, _ = self.d.bind("lead")
        self.t_work, _ = self.d.bind("worker")


class BindingTests(PeerBase):
    def test_disabled_by_default(self):
        d = b.Daemon(self.sqs, self.api, self.ledger, {LEAD: self.lead}, "acme", names=NAMES)
        self.addCleanup(d.close)
        tok, _ = d.bind("lead")
        with self.assertRaisesRegex(ValueError, "disabled"):
            d.peer_send(tok, "worker", "hi")
        self.api._commit({"id": "pdisabled1", "from_session": "worker", "from_agent_id": WORK, "to": "lead",
                          "to_agent_id": LEAD, "message": "x"})
        self.assertEqual(d.run_once(), ["held-peer-disabled"])
        self.assertEqual(self.lead.injected, [])

    def test_sender_comes_from_the_binding_not_the_request(self):
        self.bind_all()
        out = b.peer_op(self.d, {"op": "peer_send", "token": self.t_lead, "from": "worker", "from_agent_id": WORK,
                                 "to": "worker", "message": "review rev abc"})
        self.assertTrue(out["ok"], out)
        sent = self.api.calls[-1]
        self.assertEqual((sent["from_session"], sent["from_agent_id"]), ("lead", LEAD))

    def test_missing_or_forged_token_is_refused(self):
        self.bind_all()
        for tok in (None, "", "x" * 43, self.t_lead[:-1]):
            with self.assertRaisesRegex(ValueError, "binding"):
                self.d.peer_send(tok, "worker", "hi")
        self.assertEqual(self.api.calls, [])

    def test_rebind_fences_the_previous_session(self):
        old, g1 = self.d.bind("lead")
        new, g2 = self.d.bind("lead")
        self.assertEqual(g2, g1 + 1)
        with self.assertRaisesRegex(ValueError, "binding"):
            self.d.peer_send(old, "worker", "hi")
        self.assertEqual(self.d.peer_send(new, "worker", "hi")[1], "admitted")

    def test_bind_only_local_agents(self):
        with self.assertRaises(ValueError):
            self.d.bind("not-here")

    def test_local_grant_check_blocks_before_any_post(self):
        self.bind_all()
        self.api.grants = {}
        with self.assertRaisesRegex(ValueError, "not granted"):
            self.d.peer_send(self.t_lead, "worker", "hi")
        self.assertEqual(self.api.calls, [])

    def test_policy_outage_refuses_new_sends_with_a_retry_hint(self):
        self.bind_all()
        self.api.policy_down = True
        with self.assertRaisesRegex(ValueError, "same send_id"):
            self.d.peer_send(self.t_lead, "worker", "hi", send_id="s1")
        self.assertEqual(self.api.calls, [])


class RoundTripTests(PeerBase):
    def deliver_all(self):
        return self.d.run_once()

    def test_lead_to_worker_and_back_on_the_same_thread(self):
        self.bind_all()
        self.api.grants = {LEAD: [WORK]}
        with self.assertRaisesRegex(ValueError, "not granted"):
            self.d.peer_send(self.t_work, "lead", "unsolicited")
        mid, st = self.d.peer_send(self.t_lead, "worker", "Review the pinned revision")
        self.assertEqual(st, "admitted")
        self.assertEqual(self.deliver_all(), ["delivered"])
        self.assertEqual(self.work.injected, [mid])
        self.assertIn("from peer lead,", self.work.history)
        self.assertIn(f'oss_peer_reply tool with id "{mid}"', self.work.history)
        self.assertNotIn("oss_reply tool", self.work.history)

        rid, st = self.d.peer_reply(self.t_work, mid, "Review complete: approve")
        self.assertEqual(st, "admitted")
        back = self.api.calls[-1]
        self.assertEqual((back["from_session"], back["from_agent_id"], back["to"], back["to_agent_id"], back["in_reply_to"]),
                         ("worker", WORK, "lead", LEAD, mid))
        self.assertEqual(self.deliver_all(), ["delivered"])
        self.assertEqual(self.lead.injected, [rid])
        self.assertIn(f"[answering your message {mid}]", self.lead.history)
        self.assertIn("Review complete: approve", self.lead.history)
        self.assertNotIn("oss_peer_reply", self.lead.history)
        with self.assertRaisesRegex(ValueError, "not a peer message"):
            self.d.peer_reply(self.t_lead, rid, "another reply")

    def request(self):
        self.bind_all()
        mid, _ = self.d.peer_send(self.t_lead, "worker", "review")
        self.assertEqual(self.deliver_all(), ["delivered"])
        return mid

    def test_reverse_grant_alone_cannot_authorize_result(self):
        mid = self.request()
        self.api.grants = {WORK: [LEAD]}
        with self.assertRaisesRegex(ValueError, "not granted"):
            self.d.peer_reply(self.t_work, mid, "done")
        self.assertEqual(len(self.api.calls), 1)

    def test_result_rechecks_forward_grant_at_delivery(self):
        mid = self.request()
        self.d.peer_reply(self.t_work, mid, "done")
        self.api.grants = {WORK: [LEAD]}
        self.assertEqual(self.deliver_all(), ["held-peer-not-granted"])

    def test_invalid_parent_cannot_receive_result(self):
        mid = self.request()
        rid, _ = self.d.peer_reply(self.t_work, mid, "done")
        parent = self.api.rows[mid].copy()
        for change in (dict(from_agent_id=OTHER), dict(agent_id=OTHER), {"from": "other"}, dict(to="other"),
                       dict(in_reply_to="nested"), dict(expires_at="2020-01-01T00:00:00Z"), dict(expires_at=""),
                       dict(state="dead"), dict(state="replied"), dict(from_kind="bot"), dict(id="other")):
            with self.subTest(change=change):
                self.api.rows[mid] = {**parent, **change}
                self.assertEqual(self.d._peer_admit(self.api.rows[rid], LEAD)[0], "invalid-parent")
        del self.api.rows[mid]
        self.assertEqual(self.deliver_all(), ["held-peer-invalid-parent"])
        self.assertFalse(self.lead.injected)

    def test_pending_reply_fenced_by_rebind(self):
        mid = self.request()
        self.api.script = ["raise"]
        rid, _ = self.d.peer_reply(self.t_work, mid, "done")
        self.d.bind("worker")
        self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(rid)["state"], "denied")
        self.assertEqual(len(self.api.calls), 2)

    def test_uncertain_result_reconciles_after_revocation_without_reposting(self):
        mid = self.request()
        self.api.script = ["commit-then-raise"]
        rid, _ = self.d.peer_reply(self.t_work, mid, "done")
        self.api.grants = {}
        self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(rid)["state"], "admitted")
        self.assertEqual(len(self.api.calls), 2)

    def test_grant_revoked_after_admission_holds_at_delivery(self):
        self.bind_all()
        self.d.peer_send(self.t_lead, "worker", "hi")
        self.api.grants = {}
        self.assertEqual(self.deliver_all(), ["held-peer-not-granted"])
        self.assertEqual(self.work.injected, [])
        self.assertEqual(self.sqs.deleted, [])

    def test_unbound_recipient_is_held_not_injected(self):
        self.t_lead, _ = self.d.bind("lead")
        self.d.peer_send(self.t_lead, "worker", "hi")
        self.assertEqual(self.deliver_all(), ["held-peer-unbound"])
        self.assertEqual(self.work.injected, [])

    def test_policy_outage_at_delivery_retries_soon(self):
        self.bind_all()
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        self.api.policy_down = True
        self.assertEqual(self.deliver_all(), ["held-peer-policy-unavailable"])
        self.assertEqual(self.sqs.hidden[-1][1], b.RETRY_S)

    def test_stale_session_cannot_answer(self):
        self.bind_all()
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        self.deliver_all()
        new, _ = self.d.bind("worker")   # the worker session restarted and was rebound
        with self.assertRaisesRegex(ValueError, "stale session"):
            self.d.peer_reply(new, mid, "late answer")
        with self.assertRaisesRegex(ValueError, "binding"):
            self.d.peer_reply(self.t_work, mid, "late answer")
        self.assertEqual(len(self.api.calls), 1)

    def test_only_the_recipient_session_can_answer(self):
        self.bind_all()
        t_other, _ = self.d.bind("other")
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        self.deliver_all()
        with self.assertRaisesRegex(ValueError, "unknown message"):
            self.d.peer_reply(t_other, mid, "not mine")
        with self.assertRaisesRegex(ValueError, "unknown message"):
            self.d.peer_reply(self.t_lead, mid, "sender cannot answer its own message")

    def test_bot_message_cannot_be_answered_on_the_peer_route(self):
        self.bind_all()
        self.api.rows["botmsg01"] = {"id": "botmsg01", "agent_id": WORK, "to": "worker", "from": "Grok Bot",
                                     "route": "daemon", "state": "queued", "message": "hi", "expires_at": FUTURE}
        self.sqs.add("botmsg01")
        self.assertEqual(self.deliver_all(), ["delivered"])
        with self.assertRaisesRegex(ValueError, "not a peer message"):
            self.d.peer_reply(self.t_work, "botmsg01", "x")

    def test_duplicate_reply_is_one_message(self):
        self.bind_all()
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        self.deliver_all()
        r1, _ = self.d.peer_reply(self.t_work, mid, "done")
        r2, _ = self.d.peer_reply(self.t_work, mid, "done")
        self.assertEqual(r1, r2)
        self.assertEqual(len([c for c in self.api.calls if c["id"] == r1]), 1)
        self.assertEqual(self.deliver_all(), ["delivered"])
        self.sqs.add(r1)   # a duplicate wake for the same reply
        self.assertEqual(self.deliver_all(), ["already-done"])
        self.assertEqual(self.lead.injected, [r1])

    def test_same_send_id_is_one_message(self):
        self.bind_all()
        a, _ = self.d.peer_send(self.t_lead, "worker", "hi", send_id="job-1")
        b2, _ = self.d.peer_send(self.t_lead, "worker", "hi", send_id="job-1")
        self.assertEqual(a, b2)
        with self.assertRaisesRegex(ValueError, "different peer message"):
            self.d.peer_send(self.t_lead, "worker", "changed text", send_id="job-1")


class OutboxTests(PeerBase):
    def test_transport_failure_survives_restart_with_the_same_id_and_body(self):
        self.bind_all()
        self.api.script = ["raise"]
        mid, st = self.d.peer_send(self.t_lead, "worker", "hi", send_id="s1")
        self.assertEqual(st, "pending")
        first = self.api.calls[-1]
        self.start()   # daemon restart
        self.assertEqual(self.d.push_peer(), 1)
        self.assertEqual(self.api.calls[-1], first)
        self.assertEqual(self.ledger.peer_row(mid)["state"], "admitted")

    def test_403_after_an_earlier_commit_reconciles_as_admitted(self):
        self.bind_all()
        self.api.script = ["commit-then-raise"]
        mid, st = self.d.peer_send(self.t_lead, "worker", "hi")
        self.assertEqual(st, "pending")
        self.api.grants = {}   # revoked between the commit and the retry
        self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(mid)["state"], "admitted")
        self.assertEqual(len(self.api.calls), 2)   # never re-sent under a new id

    def test_403_without_a_commit_is_denied(self):
        self.bind_all()
        self.api.script = ["raise"]
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        self.api.grants = {}
        self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(mid)["state"], "denied")

    def test_sender_offline_403_stays_pending_then_gives_up(self):
        self.bind_all()
        self.api.script = [(403, {"error": "invalid peer registration or sender offline"})] * (b.PEER_MAX_TRIES + 5)
        mid, st = self.d.peer_send(self.t_lead, "worker", "hi")
        self.assertEqual(st, "pending")
        for _ in range(b.PEER_MAX_TRIES + 1):
            self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(mid)["state"], "pending")   # many tries, but only just sent
        self.assertTrue(self.api.presence_calls)   # stale presence is refreshed at once, not in 5 minutes
        self.ledger.db.execute("UPDATE peer_out SET created=created-? WHERE id=?", (b.PEER_OFFLINE_S + 1, mid))
        self.api.script = [(403, {"error": "invalid peer registration or sender offline"})]
        self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(mid)["state"], "denied")

    def test_classification_of_mailbox_answers(self):
        self.bind_all()
        cases = [((503, {"error": "publish pending"}), "pending"),
                 ((409, {"error": "peer state changed, retry with same id"}), "pending"),
                 ((409, {"error": "id conflict"}), "rejected"),
                 ((400, {"error": "invalid peer message"}), "rejected")]
        for i, (answer, want) in enumerate(cases):
            self.api.script = [answer]
            try:
                mid, st = self.d.peer_send(self.t_lead, "worker", f"case {i}")
            except ValueError:
                st = "rejected"
            self.assertEqual(st, want, answer)


class ReviewFixTests(PeerBase):
    """Regressions for the Neon review of db27f48."""

    def test_concurrent_pushes_send_each_row_once_and_never_regress_a_settled_row(self):
        self.bind_all()
        self.api.script = ["raise"]
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        gate, real = threading.Event(), self.api.peer

        def slow(body):
            gate.wait(5)
            return real(body)
        self.api.peer = slow
        threads = [threading.Thread(target=self.d.push_peer) for _ in range(4)]
        for t in threads:
            t.start()
        time.sleep(0.2)
        gate.set()
        for t in threads:
            t.join(10)
        self.assertEqual(len(self.api.calls), 2)   # the first failed attempt plus exactly one retry
        self.assertEqual(self.ledger.peer_row(mid)["state"], "admitted")
        self.ledger.mark_peer(mid, "denied", "late")   # a stale attempt finishing afterwards
        self.assertEqual(self.ledger.peer_row(mid)["state"], "admitted")

    def test_non_text_fields_are_refused_not_stringified(self):
        self.bind_all()
        for bad in ({"to": "worker", "message": None}, {"to": None, "message": "hi"},
                    {"to": "worker", "message": "hi", "send_id": 7}):
            out = b.peer_op(self.d, {"op": "peer_send", "token": self.t_lead, **bad})
            self.assertFalse(out["ok"], bad)
        out = b.peer_op(self.d, {"op": "peer_reply", "token": self.t_work, "id": "pXXXXXXXX", "message": None})
        self.assertFalse(out["ok"])
        self.assertEqual(self.api.calls, [])
        os.environ["AB_BINDING_FILE"] = str(Path(self.tmp.name) / "none.token")
        try:
            err, text = load_mcp().call_tool("oss_peer_send", {"to": "worker", "message": None})
        finally:
            os.environ.pop("AB_BINDING_FILE", None)
        self.assertTrue(err)
        self.assertIn("must be text", text)

    def test_token_write_does_not_follow_a_planted_temp_symlink(self):
        d = Path(self.tmp.name) / "bind"
        d.mkdir(mode=0o700)
        victim = Path(self.tmp.name) / "victim"
        victim.write_text("keep")
        (d / "lead.tmp").symlink_to(victim)          # the old fixed temp name
        os.symlink(victim, d / "lead.token")          # and the target itself
        b.write_token(d / "lead.token", "tok-value")
        self.assertEqual(victim.read_text(), "keep")
        self.assertFalse((d / "lead.token").is_symlink())
        self.assertEqual((d / "lead.token").read_text(), "tok-value")
        self.assertEqual(stat.S_IMODE((d / "lead.token").stat().st_mode), 0o600)
        self.assertEqual(sorted(x.name for x in d.iterdir()), ["lead.tmp", "lead.token"])


class FollowUpTests(PeerBase):
    """Non-blocking findings from the Neon review of acb6ad6."""

    def test_unbind_keeps_generations_monotonic(self):
        tok, g1 = self.d.bind("worker")
        self.ledger.unbind("worker")
        self.assertIsNone(self.ledger.bound(tok))
        _, g2 = self.d.bind("worker")
        self.assertEqual(g2, g1 + 1)

    def test_non_dict_answer_does_not_abort_the_batch(self):
        self.bind_all()
        self.api.script = ["raise", "raise"]
        a, _ = self.d.peer_send(self.t_lead, "worker", "one")
        c, _ = self.d.peer_send(self.t_lead, "worker", "two")
        self.api.script = [(502, ["not", "a", "dict"])]
        self.d.push_peer()
        self.assertEqual({self.ledger.peer_row(a)["state"], self.ledger.peer_row(c)["state"]}, {"pending", "admitted"})

    def test_reconcile_outage_is_not_counted_and_never_denies(self):
        self.bind_all()
        self.d.peer_clock = time.time
        self.api.script = ["commit-then-raise"]
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        tries = self.ledger.peer_row(mid)["tries"]
        real = self.api.get_message
        self.api.get_message = lambda m: (_ for _ in ()).throw(RuntimeError("503"))
        self.api.script = [(403, {"error": "invalid peer registration or sender offline"})] * (b.PEER_MAX_TRIES + 2)
        self.ledger.db.execute("UPDATE peer_out SET updated=updated-? WHERE id=?", (b.PEER_BACKOFF_MAX_S + 1, mid))
        for _ in range(b.PEER_MAX_TRIES + 2):
            self.d.push_peer()
        row = self.ledger.peer_row(mid)
        self.assertEqual((row["state"], row["tries"]), ("pending", tries))
        self.assertEqual(len(self.api.calls), 2)   # backoff: the outage did not spin a POST per cycle
        self.api.get_message = real
        self.ledger.db.execute("UPDATE peer_out SET updated=updated-? WHERE id=?", (b.PEER_BACKOFF_MAX_S + 1, mid))
        self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(mid)["state"], "admitted")

    def test_unreconcilable_for_a_day_is_parked_uncertain_not_denied(self):
        self.bind_all()
        self.api.script = ["commit-then-raise"]
        mid, _ = self.d.peer_send(self.t_lead, "worker", "hi")
        self.api.get_message = lambda m: (_ for _ in ()).throw(RuntimeError("503"))
        self.api.script = [(403, {"error": "invalid peer registration or sender offline"})]
        self.ledger.db.execute("UPDATE peer_out SET created=created-? WHERE id=?", (b.UNCERTAIN_S + 1, mid))
        self.d.push_peer()
        self.assertEqual(self.ledger.peer_row(mid)["state"], "uncertain")

    def test_failed_token_write_keeps_the_current_binding(self):
        db = Path(self.tmp.name) / "cli.db"
        led = b.Ledger(db)
        self.addCleanup(led.close)
        led.remember_agents({WORK: "worker"})
        tok, _ = led.bind("worker", WORK)
        cfg = Path(self.tmp.name) / "cfg.json"
        cfg.write_text(json.dumps({"ledger": str(db), "agents": {"worker": {}}}))
        blocker = Path(self.tmp.name) / "file"
        blocker.write_text("x")   # a file where the token directory should be
        with self.assertRaises(OSError):
            b.bind_cli(str(cfg), "worker", str(blocker / "worker.token"))
        with b.Ledger(db) as chk:
            self.assertEqual(chk.bound(tok)["generation"], 1)


class PresenceTests(PeerBase):
    """Found live in A1: a sender restarted between 5-minute heartbeats looked offline to the mailbox."""

    def test_heartbeat_follows_a_harness_coming_back(self):
        self.d.refresh_presence(force=False)
        first = len(self.api.presence_calls)
        self.d._presence_next = 0
        self.assertFalse(self.d.refresh_presence(force=False))   # nothing changed: no extra call
        self.lead.up = False
        self.d._presence_next = 0
        self.assertTrue(self.d.refresh_presence(force=False))
        self.lead.up = True
        self.d._presence_next = 0
        self.assertTrue(self.d.refresh_presence(force=False))
        self.assertEqual(len(self.api.presence_calls), first + 2)
        up = {a["name"]: a["up"] for a in self.api.presence_calls[-1]}
        self.assertTrue(up["lead"])

    def test_short_writes_still_store_the_whole_token(self):
        real = os.write
        b.os.write = lambda fd, data: real(fd, data[:5])   # at most 5 bytes per call
        try:
            path = b.write_token(Path(self.tmp.name) / "short" / "t.token", "x" * 43)
        finally:
            b.os.write = real
        self.assertEqual(path.read_text(), "x" * 43)

    def test_routine_check_does_not_suppress_a_forced_refresh(self):
        self.d.refresh_presence(force=False)
        n = len(self.api.presence_calls)
        self.assertTrue(self.d.refresh_presence(force=True))
        self.assertEqual(len(self.api.presence_calls), n + 1)

    def test_unnamed_adapter_does_not_cause_constant_heartbeats(self):
        self.d.adapters["ag_unnamed000001"] = ToolAdapter()
        self.d.refresh_presence(force=False)
        n = len(self.api.presence_calls)
        self.d._presence_next = 0
        self.assertFalse(self.d.refresh_presence(force=False))
        self.assertEqual(len(self.api.presence_calls), n)

    def test_failed_publish_after_bind_leaves_no_raw_token(self):
        db = Path(self.tmp.name) / "cli3.db"
        led = b.Ledger(db)
        self.addCleanup(led.close)
        led.remember_agents({WORK: "worker"})
        cfg = Path(self.tmp.name) / "cfg3.json"
        cfg.write_text(json.dumps({"ledger": str(db), "agents": {"worker": {}}}))
        out = Path(self.tmp.name) / "b3" / "worker.token"
        out.mkdir(parents=True)   # a directory where the token file should go: os.replace fails
        with self.assertRaises(SystemExit):
            b.bind_cli(str(cfg), "worker", str(out))
        self.assertEqual([x.name for x in out.parent.iterdir()], ["worker.token"])

    def test_retried_rows_back_off_instead_of_spinning(self):
        self.bind_all()
        self.d.peer_clock = time.time
        self.api.script = [(403, {"error": "invalid peer registration or sender offline"})] * 50
        self.d.peer_send(self.t_lead, "worker", "hi")
        n = len(self.api.calls)
        for _ in range(10):
            self.d.push_peer()
        self.assertEqual(len(self.api.calls), n)   # within the backoff window: no new POSTs

    def test_presence_refresh_is_rate_limited(self):
        self.assertTrue(self.d.refresh_presence())
        self.assertFalse(self.d.refresh_presence())

    def test_bind_refuses_a_weak_supplied_token(self):
        for bad in ("short", "x" * 42, "a" * 50 + "/", 12345):
            with self.assertRaises(ValueError):
                self.ledger.bind("worker", WORK, bad)
        self.assertIsNone(self.ledger.binding_of("worker"))

    def test_failed_ledger_bind_leaves_the_old_token_file_and_binding(self):
        db = Path(self.tmp.name) / "cli2.db"
        led = b.Ledger(db)
        self.addCleanup(led.close)
        led.remember_agents({WORK: "worker"})
        cfg = Path(self.tmp.name) / "cfg2.json"
        cfg.write_text(json.dumps({"ledger": str(db), "agents": {"worker": {}}}))
        out = Path(self.tmp.name) / "b2" / "worker.token"
        b.bind_cli(str(cfg), "worker", str(out))
        old = out.read_text()
        real = b.Ledger.bind
        b.Ledger.bind = lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked"))
        try:
            with self.assertRaises(sqlite3.OperationalError):
                b.bind_cli(str(cfg), "worker", str(out))
        finally:
            b.Ledger.bind = real
        self.assertEqual(out.read_text(), old)
        with b.Ledger(db) as chk:
            self.assertEqual(chk.bound(old)["generation"], 1)
        self.assertEqual([x.name for x in out.parent.iterdir()], ["worker.token"])   # no temp left behind


class SurfaceTests(PeerBase):
    def test_socket_and_spool_carry_peer_ops(self):
        self.bind_all()
        sock = Path(tempfile.mkdtemp(dir="/tmp")) / "s.sock"
        self.addCleanup(lambda: sock.unlink(missing_ok=True))
        srv = b.serve_socket(self.d, sock)
        self.addCleanup(srv.close)
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(str(sock))
        c.sendall(json.dumps({"op": "peer_send", "token": self.t_lead, "to": "worker", "message": "hi"}).encode() + b"\n")
        out = json.loads(c.recv(65536))
        c.close()
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["state"], "admitted")

        spool = Path(self.tmp.name) / "spool"
        spool.mkdir(mode=0o700)
        (spool / "r1.json").write_text(json.dumps({"op": "peer_status", "token": self.t_lead, "id": out["id"]}))
        b.serve_spool(self.d, spool, once=True)
        res = json.loads((spool / "r1.out").read_text())
        self.assertEqual((res["ok"], res["state"]), (True, "admitted"))
        (spool / "r2.json").write_text(json.dumps({"op": "peer_status", "token": self.t_work, "id": out["id"]}))
        b.serve_spool(self.d, spool, once=True)
        self.assertFalse(json.loads((spool / "r2.out").read_text())["ok"])   # another session's message

    def test_peer_tools_need_an_owner_only_binding_file(self):
        os.environ.pop("AB_BINDING_FILE", None)
        self.assertNotIn("oss_peer_send", {t["name"] for t in load_mcp().TOOLS})
        tok = Path(self.tmp.name) / "lead.token"
        b.write_token(tok, "secret-token-value")
        self.assertEqual(stat.S_IMODE(tok.stat().st_mode), 0o600)
        os.environ["AB_BINDING_FILE"] = str(tok)
        try:
            mcp = load_mcp()
            self.assertIn("oss_peer_reply", {t["name"] for t in mcp.TOOLS})
            self.assertEqual(mcp.binding_token(), "secret-token-value")
            os.chmod(tok, 0o644)
            self.assertIsNone(mcp.binding_token())
            err, text = mcp.call_tool("oss_peer_send", {"to": "worker", "message": "hi"})
            self.assertTrue(err)
            self.assertNotIn("secret-token-value", text)
        finally:
            os.environ.pop("AB_BINDING_FILE", None)

    def test_bind_cli_is_offline_owner_only_and_never_prints_the_token(self):
        db = Path(self.tmp.name) / "cli.db"
        led = b.Ledger(db)
        self.addCleanup(led.close)
        led.remember_agents({WORK: "worker"})
        cfg = Path(self.tmp.name) / "cfg.json"
        cfg.write_text(json.dumps({"ledger": str(db), "agents": {"worker": {"adapter": "claude", "inbox": "x"}}}))
        out = Path(self.tmp.name) / "bind" / "worker.token"
        script = Path(__file__).resolve().parents[1] / "oss" / "bridged.py"
        runs = [subprocess.run([sys.executable, "-I", "-B", str(script), "bind", str(cfg), "worker", str(out)],
                               capture_output=True, text=True, timeout=30) for _ in range(2)]
        for r in runs:
            self.assertEqual(r.returncode, 0, r.stderr)
        info = [json.loads(r.stdout) for r in runs]
        self.assertEqual([i["generation"] for i in info], [1, 2])
        token = out.read_text()
        self.assertTrue(all(token not in r.stdout + r.stderr for r in runs))
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        with b.Ledger(db) as chk:
            self.assertEqual(chk.bound(token)["generation"], 2)


if __name__ == "__main__":
    unittest.main()
