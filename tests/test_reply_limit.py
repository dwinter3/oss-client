"""REPLY-GRANT-01f: the hub (agent-bridge #427) accepts at most 3 distinct replies to one peer parent and refuses the next with
409 {"error": "reply limit reached for this message", "code": "E_CONFLICT"}. The client must show that as a clear error and never retry it.

Where the retry used to happen: a peer reply is queued in the daemon's ledger (peer_out) and pushed to the hub; a 409 that is not "id conflict" stayed
`pending`, and a pending row is re-sent on every push. So the 4th reply was re-sent forever and the tool said "pending". Fakes only: a fake hub and a
fake daemon call; no network, no real daemon socket."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
import bridged as b  # noqa: E402
from test_bridged import load_mcp  # noqa: E402
from test_peer_bind import PeerBase  # noqa: E402

LIMIT = (409, {"error": "reply limit reached for this message", "code": "E_CONFLICT"})
REASON = "reply refused by the hub: reply limit reached for this message (E_CONFLICT); the parent has reached the hub's reply limit"


class CapHub:
    """The fake mailbox plus handler.ts's cap: 3 distinct accepted replies per parent; an id already accepted is answered 202 again (no new slot)."""

    def __init__(self, api, cap=3):
        self.api, self.cap, self.real, self.replies = api, cap, api.peer, {}
        api.peer = self.peer

    def peer(self, body):
        parent = body.get("in_reply_to")
        if parent and body["id"] not in self.api.rows:
            if len(self.replies.setdefault(parent, set())) >= self.cap:
                self.api.calls.append(json.loads(json.dumps(body)))
                return LIMIT
        out = self.real(body)
        if parent and out[0] == 202:
            self.replies.setdefault(parent, set()).add(body["id"])
        return out


class ReplyLimit(PeerBase):
    def parent(self):
        self.bind_all()
        mid, _ = self.d.peer_send(self.t_lead, "worker", "please review")
        self.assertEqual(self.d.run_once(), ["delivered"])
        return mid

    def hub_calls(self, rid):
        return [c for c in self.api.calls if c["id"] == rid]

    def test_the_fourth_reply_is_refused_clearly_and_sent_exactly_once(self):
        CapHub(self.api)
        mid = self.parent()
        ids = [self.d.peer_reply(self.t_work, mid, f"answer {i}")[0] for i in range(3)]
        self.assertEqual(len(set(ids)), 3)
        before = len(self.api.calls)
        with self.assertRaises(ValueError) as cm:
            self.d.peer_reply(self.t_work, mid, "answer 4")
        self.assertIn(REASON, str(cm.exception))
        self.assertEqual(len(self.api.calls) - before, 1, "one hub call for the refused reply")
        rid = self.api.calls[-1]["id"]
        self.assertEqual(self.ledger.peer_row(rid)["state"], "rejected")
        self.assertEqual(self.ledger.peer_row(rid)["reason"], REASON)
        for _ in range(5):                                           # later pushes (the daemon's loop) never send it again
            self.d.push_peer()
        self.assertEqual(len(self.hub_calls(rid)), 1)
        self.assertEqual(len(self.api.calls) - before, 1)

    def test_a_retry_of_an_accepted_reply_still_works_at_the_cap_and_takes_no_slot(self):
        hub = CapHub(self.api)
        mid = self.parent()
        ids = [self.d.peer_reply(self.t_work, mid, f"answer {i}")[0] for i in range(3)]
        again, state = self.d.peer_reply(self.t_work, mid, "answer 2")   # the same text is the same id
        self.assertEqual((again, state), (ids[2], "admitted"))
        self.assertEqual(len(hub.replies[mid]), 3)

    def test_a_different_409_and_a_5xx_keep_todays_behaviour(self):
        mid = self.parent()
        cases = [((409, {"error": "peer state changed, retry with same id"}), "pending"),
                 ((503, {"error": "publish pending"}), "pending"),
                 ((409, {"error": "id conflict"}), "rejected"),
                 ((400, {"error": "invalid peer message"}), "rejected"),
                 ((409, {"error": "reply limit reached for this message"}), "pending"),            # no code: not the hub's limit answer, unchanged
                 ((409, {"error": "reply limit reached for this message", "code": "E_OTHER"}), "pending")]
        for i, (answer, want) in enumerate(cases):
            self.api.script = [answer]
            try:
                _, st = self.d.peer_reply(self.t_work, mid, f"case {i}")
            except ValueError:
                st = "rejected"
            self.assertEqual(st, want, answer)

    def test_a_different_text_with_the_same_prefix_is_not_the_limit_answer_and_stays_pending(self):
        mid = self.parent()
        for text in ("reply limit exceeded", "reply limit reached for this message, retry", "Reply limit reached for this message"):
            self.api.script = [(409, {"error": text, "code": "E_CONFLICT"})]
            rid, st = self.d.peer_reply(self.t_work, mid, "x " + text)
            self.assertEqual(st, "pending", text)                       # only the exact text is final: a prefix or case match must not be
            self.assertEqual(self.ledger.peer_row(rid)["state"], "pending")

    def test_pending_answers_are_still_retried_by_the_push_loop(self):
        mid = self.parent()
        self.api.script = [(409, {"error": "peer state changed, retry with same id"})]
        rid, st = self.d.peer_reply(self.t_work, mid, "later")
        self.assertEqual(st, "pending")
        self.assertEqual(self.d.push_peer(), 1)                       # the next push sends it again and it is admitted
        self.assertEqual(self.ledger.peer_row(rid)["state"], "admitted")

    def test_the_limit_text_on_a_send_is_not_special(self):
        self.bind_all()
        self.api.script = [LIMIT]
        _, st = self.d.peer_send(self.t_lead, "worker", "hi")         # only a reply (in_reply_to) can hit the reply limit
        self.assertEqual(st, "pending")

    def test_a_successful_reply_is_unchanged(self):
        mid = self.parent()
        rid, st = self.d.peer_reply(self.t_work, mid, "done")
        self.assertEqual(st, "admitted")
        self.assertEqual(self.ledger.peer_row(rid)["state"], "admitted")
        self.assertEqual(len(self.hub_calls(rid)), 1)

    def test_the_socket_op_answers_not_ok_with_the_refusal(self):
        CapHub(self.api, cap=0)
        mid = self.parent()
        out = b.peer_op(self.d, {"op": "peer_reply", "token": self.t_work, "id": mid, "message": "x"})
        self.assertEqual(out["ok"], False)
        self.assertIn(REASON, out["error"])

    def test_the_tool_returns_an_error_naming_the_code_and_text_after_one_daemon_call(self):
        CapHub(self.api, cap=0)
        mid = self.parent()
        mcp = load_mcp()
        calls = []

        def fake_daemon(req, path=None):
            calls.append(req)
            return b.peer_op(self.d, req)
        tok = Path(self.tmp.name) / "work.token"
        b.write_token(tok, self.t_work)
        with mock.patch.object(mcp, "BINDING_FILE", str(tok)), mock.patch.object(mcp, "daemon_call", fake_daemon):
            is_err, text = mcp.call_tool("oss_peer_reply", {"id": mid, "message": "x"})
        self.assertTrue(is_err)
        self.assertIn("reply limit reached for this message", text)
        self.assertIn("E_CONFLICT", text)
        self.assertIn("the parent has reached the hub's reply limit", text)
        self.assertNotIn(" 3 ", text, "the hub's constant is not copied into the client text")
        self.assertEqual(len(calls), 1, "the tool makes one daemon call and does not retry")
        self.assertEqual(len([c for c in self.api.calls if c.get("in_reply_to") == mid]), 1, "and the hub got one request")

    def test_the_reply_tool_has_no_send_id_because_the_reply_id_comes_from_the_text(self):
        mcp = load_mcp()
        schema = next(t for t in mcp.PEER_TOOLS if t["name"] == "oss_peer_reply")["inputSchema"]
        self.assertEqual(sorted(schema["properties"]), ["id", "message"])


if __name__ == "__main__":
    unittest.main()
