"""NO-POLL: the daemon's wake socket. A loopback fake hub speaks just enough RFC 6455 to prove: the key goes in a header (never the
URL), the client subscribes with its agent ids, a pushed wake frame sets the event, a reconnect sets it once (catch-up), and a dead
socket flips `up` False so the daemon falls back to its slow long-poll."""
import base64, hashlib, json, socket, sys, threading, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged as b  # noqa: E402

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FakeHub:
    def __init__(self):
        self.srv = socket.socket(); self.srv.bind(("127.0.0.1", 0)); self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.headers, self.subs, self.conn = [], [], None
        self.refuse = False   # answer sub with an error frame instead of an ack
        self.ready = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            req = b""
            while b"\r\n\r\n" not in req:
                req += c.recv(4096)
            lines = req.decode().split("\r\n")
            self.headers.append({k.lower(): v for k, v in (l.split(": ", 1) for l in lines[1:] if ": " in l)})
            self.request_line = lines[0]
            acc = base64.b64encode(hashlib.sha1((self.headers[-1]["sec-websocket-key"] + GUID).encode()).digest()).decode()
            c.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % acc).encode())
            self.conn = c
            threading.Thread(target=self._read, args=(c,), daemon=True).start()

    def _read(self, c):
        try:
            while True:
                h = c.recv(2)
                if len(h) < 2:
                    return
                n = h[1] & 0x7F
                mask = c.recv(4)
                data = b""
                while len(data) < n:
                    data += c.recv(n - len(data))
                data = bytes(x ^ mask[i % 4] for i, x in enumerate(data))
                if h[0] & 0x0F == 1:
                    self.subs.append(json.loads(data)); self.ready.set()
                    self.push({"t": "error", "error": "agent not allowed"} if self.refuse else {"t": "subscribed"})
        except OSError:
            return

    def push(self, obj):
        p = json.dumps(obj).encode()
        self.conn.sendall(bytes([0x81, len(p)]) + p)


def wait_for(pred, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


class WakeSocketTest(unittest.TestCase):
    def test_subscribe_push_reconnect_and_fallback(self):
        hub = FakeHub()
        ev = threading.Event()
        ws = b.WakeSocket(f"ws://127.0.0.1:{hub.port}/v1", "secret-key-value", lambda: ["ag_" + "a" * 16], ev)
        ws.start()
        try:
            self.assertTrue(hub.ready.wait(5))
            self.assertTrue(wait_for(lambda: ws.up))
            self.assertEqual(hub.headers[0]["authorization"], "Bearer secret-key-value")
            self.assertNotIn("secret", hub.request_line)                      # never in the URL
            self.assertEqual(hub.subs[0], {"op": "sub", "agents": ["ag_" + "a" * 16]})
            self.assertTrue(ev.is_set()); ev.clear()                          # the connect catch-up
            hub.push({"t": "wake", "agent": "ag_" + "a" * 16, "id": "m1"})
            self.assertTrue(ev.wait(5))                                       # a push wakes the daemon
            ev.clear()
            hub.conn.shutdown(socket.SHUT_RDWR); hub.conn.close()            # the hub goes away (shutdown: close() alone does not FIN while another thread is in recv)
            self.assertTrue(wait_for(lambda: not ws.up))                      # -> slow fallback
            self.assertTrue(ev.is_set())                                      # the loop is told to look
            self.assertTrue(wait_for(lambda: ws.up, 8))                       # reconnects by itself
        finally:
            ws.stop()

    def test_a_refused_subscription_never_counts_as_up(self):
        hub = FakeHub(); hub.refuse = True
        ws = b.WakeSocket(f"ws://127.0.0.1:{hub.port}/v1", "k", lambda: ["ag_" + "b" * 16], threading.Event())
        ws.start()
        try:
            self.assertTrue(hub.ready.wait(5))
            time.sleep(1.0)
            self.assertFalse(ws.up, "no ack: the daemon stays on its SQS fallback")
        finally:
            ws.stop()

    def test_routine_reconnect_does_not_warn_but_a_long_outage_does(self):
        logs = []
        orig = b.log
        b.log = lambda event, **kw: logs.append((event, kw))
        try:
            ws = b.WakeSocket("ws://127.0.0.1:1/v1", "k", lambda: [], threading.Event())   # nothing listens: every attempt fails
            ws.GRACE_S, ws.BACKOFF_MAX_S = 1.0, 1   # attempts every ~1-2 s so the check does not depend on the backoff schedule
            ws.start()
            time.sleep(0.5)
            self.assertFalse([e for e, _ in logs if e == "wake-down"], "inside the grace period: silent")
            self.assertTrue(wait_for(lambda: any(e == "wake-down" for e, _ in logs), 20), "past the grace period: WARN")
            self.assertEqual(len([e for e, _ in logs if e == "wake-down"]), 1, "then at most once per 5 minutes")
        finally:
            b.log = orig
            ws.stop()

    def test_plain_ws_only_on_loopback(self):
        ws = b.WakeSocket("ws://example.com/v1", "k", lambda: [], threading.Event())
        with self.assertRaises(ValueError):
            ws._connect()

    def test_drain_reports_stuck_work(self):
        d = b.Daemon.__new__(b.Daemon)
        seq = iter([["delivered", "held-no-adapter"], []])
        d.run_once = lambda wait=0: next(seq)
        out, again = d.drain()
        self.assertEqual(again, b.HOLD_S)
        d.run_once = (lambda it=iter([["delivered"], []]): lambda wait=0: next(it))()
        self.assertEqual(d.drain()[1], None)
        d.run_once = (lambda it=iter([["error"], []]): lambda wait=0: next(it))()
        self.assertEqual(d.drain()[1], b.LEASE_S + 2, "an errored message is in flight until its lease expires")


if __name__ == "__main__":
    unittest.main()
