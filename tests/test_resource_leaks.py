"""MCP-CLOSE-01: the files, connections and error responses the package opens are closed again.

The whole suite also runs with ResourceWarning promoted to an error (tools/test.sh), which catches any leak at the
moment it happens. These tests pin the three production paths that used to leak, so each fails on its own."""
import gc, io, json, os, sys, tempfile, unittest, urllib.error, warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged as b, oss_mcp  # noqa: E402


class Closed(unittest.TestCase):
    def leaks(self, fn):
        gc.collect()                      # garbage that other tests left behind is theirs, not this call's
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always", ResourceWarning)
            fn()
            gc.collect()
        return [str(w.message) for w in seen if issubclass(w.category, ResourceWarning)]

    def test_cursor_read_closes_the_file_and_keeps_its_behaviour(self):
        with tempfile.TemporaryDirectory() as d:
            cur = Path(d) / "inbox.pull.jsonl.cursor"
            cur.write_text("12345:678\n")
            cur.chmod(0o600)      # a cursor this process wrote is 0600; a loose one is not trusted (PULL-CURSOR-02)
            got = []
            self.assertEqual(self.leaks(lambda: got.append(oss_mcp._read_cursor(str(cur)))), [])
            self.assertEqual(got, [(12345, 678)])
            cur.write_text("garbage")
            cur.chmod(0o600)
            self.assertEqual(oss_mcp._read_cursor(str(cur)), (0, 0))
            self.assertEqual(oss_mcp._read_cursor(str(Path(d) / "missing")), (0, 0))

    def test_daemon_close_releases_the_reply_connection_and_the_ledger_is_the_callers(self):
        with tempfile.TemporaryDirectory() as d:
            led = b.Ledger(Path(d) / "l.db")
            dm = b.Daemon(None, None, led, {}, "acme")
            dm.close()
            with self.assertRaises(Exception):
                dm.replies.db.execute("SELECT 1")          # closed
            led.db.execute("SELECT 1")                      # the caller's own connection is still open
            led.close()

    def test_http_error_responses_are_closed_after_the_body_is_read(self):
        class Body(io.BytesIO):
            closed_seen = False
            def close(self):
                Body.closed_seen = True
                super().close()
        err = urllib.error.HTTPError("http://x/", 409, "conflict", {}, Body(b'{"error": "id conflict"}'))
        def boom(*a, **k):
            raise err
        api = b.Api("http://x", "key", timeout=1)
        orig = b.urllib.request.urlopen
        b.urllib.request.urlopen = boom
        try:
            out = api._req("POST", "/v1/hub/peer", {})
        finally:
            b.urllib.request.urlopen = orig
        self.assertEqual(out, (409, {"error": "id conflict"}))
        self.assertTrue(Body.closed_seen)


if __name__ == "__main__":
    unittest.main()
