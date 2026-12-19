"""TEST-FLAKE-02: closing the daemon's listening socket ends its accept loop, so a stale loop can never answer a later listener's clients.

Seen on CI (Linux): test_valid_names_are_unchanged failed with "daemon serves agent: not loaded" because the previous test's accept loop, still
blocked in accept() after srv.close(), accepted the next test's connection and answered `status` from its own, finished daemon.
"""
import sys, tempfile, threading, unittest  # noqa: E401
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged as b  # noqa: E402
from oss.daemonclient import ask  # noqa: E402


def stub(*names):
    return SimpleNamespace(names={f"ag_{n}": n for n in names}, adapters={}, peer_enabled=False)


class ListenerClose(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")     # short path: AF_UNIX limit
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self._log = b.log
        b.log = lambda event, **kw: None
        self.addCleanup(lambda: setattr(b, "log", self._log))

    def test_close_stops_the_accept_loop(self):
        srv = b.serve_socket(stub("a"), str(self.dir / "a.sock"))
        self.assertEqual(ask(str(self.dir / "a.sock"), {"op": "status"})["agents"], ["a"])    # the loop is up and blocked in accept()
        self.assertTrue(srv.thread.is_alive())
        srv.close()
        srv.thread.join(5)
        self.assertFalse(srv.thread.is_alive(), "the accept loop is still blocked after close()")

    def test_close_twice_is_harmless(self):
        srv = b.serve_socket(stub("a"), str(self.dir / "a.sock"))
        srv.close()
        srv.close()
        srv.thread.join(5)
        self.assertFalse(srv.thread.is_alive())

    def test_the_next_listener_is_never_answered_by_a_closed_one(self):
        """Close one listener and open another straight away (the new socket usually gets the old fd number): every client of the
        new one is answered by the new daemon."""
        for i in range(40):
            old = b.serve_socket(stub("old"), str(self.dir / f"o{i}.sock"))
            self.assertEqual(ask(str(self.dir / f"o{i}.sock"), {"op": "status"})["agents"], ["old"])
            old.close()
            new = b.serve_socket(stub("new"), str(self.dir / f"n{i}.sock"))
            self.addCleanup(new.close)
            for _ in range(3):
                self.assertEqual(ask(str(self.dir / f"n{i}.sock"), {"op": "status"})["agents"], ["new"], f"round {i}")
            old.thread.join(5)
            self.assertFalse(old.thread.is_alive(), f"round {i}")

    def test_the_loop_thread_is_the_one_serve_socket_started(self):
        srv = b.serve_socket(stub("a"), str(self.dir / "a.sock"))
        self.addCleanup(srv.close)
        self.assertIsInstance(srv.thread, threading.Thread)
        self.assertTrue(srv.thread.daemon)


if __name__ == "__main__":
    unittest.main()
