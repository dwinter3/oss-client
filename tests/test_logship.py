"""OBS-02: the daemon's log shipper (batching, redaction, rate limits, opt-in, never raises)."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
import bridged as b  # noqa: E402


class FakeApi:
    def __init__(self, status=200):
        self.status, self.calls = status, []

    def _req(self, method, path, body=None):
        self.calls.append((method, path, body))
        if isinstance(self.status, Exception):
            raise self.status
        return self.status, {}


class LogShipperTests(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.api = FakeApi()
        self.s = b.LogShipper(self.api, interval=60, max_batch=3, clock=lambda: self.t[0])

    def test_levels_and_codes(self):
        self.assertEqual(b.level_of("socket-accept-error", {}), "ERROR")
        self.assertEqual(b.level_of("no-adapter", {}), "WARN")
        self.assertEqual(b.level_of("delivered", {}), "INFO")
        self.assertEqual(b.level_of("delivered", {"error": "X"}), "ERROR")

    def test_info_never_offered_and_duplicates_collapse(self):
        _SHIP = b._SHIP
        _SHIP["s"] = self.s
        self.addCleanup(lambda: _SHIP.update(s=None))
        with mock.patch("sys.stderr"):
            b.log("delivered", id="m1")
            for _ in range(5):
                b.log("no-adapter", id="m2")
            b.log("poll-error", error="URLError")
        self.assertEqual(self.s.flush(), 2)
        _, path, body = self.api.calls[0]
        self.assertEqual(path, "/v1/hub/logs")
        recs = {r["event"]: r for r in body["records"]}
        self.assertEqual(recs["no-adapter"]["count"], 5)
        self.assertEqual(recs["no-adapter"]["level"], "WARN")
        self.assertEqual(recs["poll-error"]["error_code"], "E_POLL_ERROR")
        self.assertNotIn("delivered", recs)

    def test_secrets_are_scrubbed_and_secret_keys_dropped(self):
        self.s.offer({"level": "ERROR", "event": "x-failed", "error_code": "E_X", "detail": "Authorization: Bearer abcdefghijklmnop token=hunter2hunter2", "hub_key": "k" * 40, "body": "full request"})
        self.s.flush()
        rec = self.api.calls[0][2]["records"][0]
        self.assertNotIn("hub_key", rec)
        self.assertNotIn("body", rec)
        self.assertNotIn("abcdefghijklmnop", json.dumps(rec))
        self.assertNotIn("hunter2", json.dumps(rec))

    def test_batch_is_bounded_and_overflow_is_counted(self):
        for i in range(20):
            self.s.offer({"level": "ERROR", "event": f"e{i}-failed", "error_code": f"E{i}"})
        self.assertEqual(self.s.flush(), 3)
        self.assertLessEqual(len(self.api.calls[0][2]["records"]), 3)
        self.assertGreater(self.s.overflow + len(self.s.pending), 0)

    def test_throttle_and_errors_back_off_and_never_raise(self):
        self.s.offer({"level": "ERROR", "event": "a-failed", "error_code": "E_A"})
        self.api.status = 429
        with mock.patch("sys.stderr"):
            self.assertEqual(self.s.flush(), 0)
        self.assertEqual(self.s.backoff_until, 1300.0)
        self.s.offer({"level": "ERROR", "event": "b-failed", "error_code": "E_B"})
        self.assertEqual(self.s.flush(), 0)           # still backing off: nothing sent
        self.assertEqual(len(self.api.calls), 1)
        self.t[0] = 1301.0
        self.api.status = OSError("down")
        with mock.patch("sys.stderr"):
            self.assertEqual(self.s.flush(), 0)       # transport error is swallowed
        self.t[0] = 5000.0
        self.api.status = 200
        self.s.offer({"level": "ERROR", "event": "c-failed", "error_code": "E_C"})
        self.assertEqual(self.s.flush(), 1)

    def test_off_by_default(self):
        self.assertIsNone(b._SHIP["s"])


if __name__ == "__main__":
    unittest.main()


class JoinConsentTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.d = Path(tempfile.mkdtemp())
        self.p = self.d / "bridged.json"
        self.p.write_text(json.dumps({"api": "x"}))
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from oss import cli
        self.cli = cli

    def run_ask(self, share=None, tty=False, answer="", cfg=None):
        a = mock.Mock(share_logs=share)
        cfg = cfg if cfg is not None else {"api": "x"}
        with mock.patch("sys.stdin") as stdin, mock.patch("builtins.input", return_value=answer), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            stdin.isatty.return_value = tty
            self.cli.ask_share_logs(a, self.p, cfg)
        return json.loads(self.p.read_text())

    def test_non_interactive_default_is_off_and_writes_nothing(self):
        self.assertNotIn("ship_logs", self.run_ask())

    def test_flag_and_prompt(self):
        self.assertIs(self.run_ask(share="yes")["ship_logs"], True)
        self.assertIs(self.run_ask(share="no")["ship_logs"], False)
        self.assertIs(self.run_ask(tty=True, answer="y")["ship_logs"], True)
        self.assertIs(self.run_ask(tty=True, answer="")["ship_logs"], False)   # default N

    def test_not_asked_twice(self):
        out = self.run_ask(tty=True, answer="y", cfg={"api": "x", "ship_logs": False})
        self.assertNotIn("ship_logs", out)   # file untouched: the earlier answer stands
