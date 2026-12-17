"""Peer assignment handover across lead session fencing and daemon restart. Offline fake mailbox only."""
import sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_peer_bind import PeerBase  # noqa: E402


class HandoverTests(PeerBase):
    def setUp(self):
        super().setUp()
        self.t_lead1, self.g_lead1 = self.d.bind("lead")
        self.t_work, _ = self.d.bind("worker")

    def assign_and_answer(self):
        """Have generation 1 assign work, deliver it, then let the worker answer."""
        assignment, state = self.d.peer_send(self.t_lead1, "worker", "Review this revision", send_id="review-1")
        self.assertEqual(state, "admitted")
        self.assertEqual(self.d.run_once(), ["delivered"])
        self.assertEqual(self.work.injected, [assignment])
        answer, state = self.d.peer_reply(self.t_work, assignment, "Review complete")
        self.assertEqual(state, "admitted")
        return assignment, answer

    def test_answer_hands_over_to_current_lead_once_across_restart(self):
        assignment, answer = self.assign_and_answer()
        self.t_lead2, self.g_lead2 = self.d.bind("lead")
        self.assertEqual(self.g_lead2, self.g_lead1 + 1)

        # Injection succeeds, but the mailbox receipt is refused. This is the crash window.
        real_receipt = self.api.receipt
        refused = [True]

        def receipt_once(mid, state, **fields):
            if mid == answer and refused[0]:
                refused[0] = False
                return False
            return real_receipt(mid, state, **fields)

        self.api.receipt = receipt_once
        self.assertEqual(self.d.run_once(), ["receipt-pending"])
        self.assertEqual(self.lead.injected, [answer])
        delivered = self.ledger.delivered_generation(answer)
        self.assertEqual((delivered["state"], delivered["generation"]), ("injected", self.g_lead2))

        # The former lead binding is fenced for every peer operation, even during that window.
        for operation in (
            lambda: self.d.peer_send(self.t_lead1, "worker", "stale send"),
            lambda: self.d.peer_reply(self.t_lead1, answer, "stale reply"),
            lambda: self.d.peer_status(self.t_lead1, assignment),
        ):
            with self.assertRaisesRegex(ValueError, "binding"):
                operation()

        # A duplicate wake arrives while the first delivery is still unacknowledged. A new daemon
        # process sees the durable injected row and only settles it; it must not inject again.
        self.sqs.add(answer, receives=2)
        self.start()
        self.assertEqual(self.d.run_once(), ["delivered"])
        self.assertEqual(self.lead.injected, [answer])
        self.assertEqual(self.ledger.delivered_generation(answer)["generation"], self.g_lead2)
        self.assertEqual(self.api.receipts.count((answer, "delivered")), 1)

        self.sqs.add(answer, receives=3)
        self.assertEqual(self.d.run_once(), ["already-done"])
        self.assertEqual(self.lead.injected, [answer])

    def test_answer_waits_for_a_live_lead_binding(self):
        _, answer = self.assign_and_answer()
        self.ledger.unbind("lead")
        deleted_before = len(self.sqs.deleted)

        self.assertEqual(self.d.run_once(), ["held-peer-unbound"])
        self.assertEqual(self.lead.injected, [])
        self.assertEqual(len(self.sqs.deleted), deleted_before)
        self.assertEqual(self.api.rows[answer]["state"], "queued")

        self.t_lead2, self.g_lead2 = self.d.bind("lead")
        self.assertEqual(self.g_lead2, self.g_lead1 + 1)
        self.sqs.add(answer, receives=2)
        self.assertEqual(self.d.run_once(), ["delivered"])
        self.assertEqual(self.lead.injected, [answer])
        self.assertEqual(self.ledger.delivered_generation(answer)["generation"], self.g_lead2)


if __name__ == "__main__":
    unittest.main()
