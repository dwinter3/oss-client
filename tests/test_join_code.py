"""ONBOARD-02i: `oss join --code` against a fake registry. Nothing is ever written; no token is ever shown."""
import contextlib, io, json, os, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli, redeem  # noqa: E402

TOKEN = "TOKEN-must-never-appear-9f8e7d"
DEVCODE = "DEVICE-CODE-must-never-appear-1a2b"
DEVICE = {"device_id": "dev-1", "device_code": DEVCODE, "user_code": "A1B2C3D4E5", "verification_uri": "https://console.example/activate",
          "expires_at": 4_000_000_000, "interval": 5}
REDEEMED = {"redeemed": True, "tenant": "qa-tenant", "hosted_compute": False, "hosted_worker": False, "worker": "byo", "device": DEVICE}


class Fake:
    """Scripted registry: `redeem` is (status, body); `polls` a list of (status, body), the last one repeating."""
    def __init__(self, redeem_resp=(201, REDEEMED), polls=()):
        self.redeem_resp, self.polls, self.calls, self.bodies = redeem_resp, list(polls), [], []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                fake.bodies.append(json.loads(self.rfile.read(n) or b"{}"))
                fake.calls.append(self.path)
                if self.path == "/v1/install/redeem":
                    st, body = fake.redeem_resp
                else:
                    st, body = fake.polls.pop(0) if len(fake.polls) > 1 else fake.polls[0]
                raw = json.dumps(body).encode()
                self.send_response(st)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


def tree(root):
    return sorted((str(p.relative_to(root)), p.stat().st_size) for p in Path(root).rglob("*"))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.home = self.root / "home"
        (self.home / "bin").mkdir(parents=True)
        for k in ("OSS_DAEMON_CONFIG", "OSS_AGENT", "OSS_REGISTRY_URL"):
            os.environ.pop(k, None)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "OSS_HOME": str(self.home / ".oss"), "PATH": str(self.home / "bin")})
        env.start(); self.addCleanup(env.stop)
        self.sleeps, self.clock = [], [1_000_000_000.0]
        for name, fn in (("_sleep", lambda s: (self.sleeps.append(s), self.clock.__setitem__(0, self.clock[0] + s))),
                         ("_now", lambda: self.clock[0])):
            p = mock.patch.object(redeem, name, fn); p.start(); self.addCleanup(p.stop)
        self.servers = []

    def fake(self, *a, **k):
        f = Fake(*a, **k)
        self.servers.append(f)
        self.addCleanup(f.close)
        return f

    def join(self, *extra, code="exampleInstallCode1"):
        out, err = io.StringIO(), io.StringIO()
        argv = ["join", "--harness", "opencode", "--agent", "sunny-bot", "--session", "s", *(["--code", code] if code else []), *extra]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = cli.main(argv)
            except SystemExit as e:
                rc = e.code if isinstance(e.code, int) else 1
                if not isinstance(e.code, int) and e.code:
                    err.write(str(e.code) + "\n")
        return rc, out.getvalue(), err.getvalue()

    def assert_clean(self, before, *streams):
        self.assertEqual(before, tree(self.root))
        for blob in streams:
            self.assertNotIn(TOKEN, blob)
            self.assertNotIn(DEVCODE, blob)
        for p in self.root.rglob("*"):
            if p.is_file():
                self.assertNotIn(TOKEN, p.read_text(errors="replace"))


class Usage(Base):
    def test_registry_url_is_required_and_both_ways_are_named(self):
        before = tree(self.root)
        rc, out, err = self.join()
        self.assertEqual(rc, 2)
        self.assertIn("--registry-url", err)
        self.assertIn("OSS_REGISTRY_URL", err)
        self.assert_clean(before, out, err)

    def test_https_is_enforced_and_loopback_http_is_allowed(self):
        for bad in ("http://example.com", "ftp://x", "https://", "https://u:p@example.com", "example.com", "http://127.0.0.1.evil.com"):
            with self.subTest(url=bad):
                rc, _, err = self.join("--registry-url", bad)
                self.assertEqual(rc, 2)
                self.assertIn("https", err)
        f = self.fake()
        self.assertEqual(self.join("--registry-url", f.url, "--dry-run")[0], 0)

    def test_env_and_remembered_url_are_used_in_that_order(self):
        f = self.fake(polls=[(200, {"state": "authorized", "access_token": TOKEN})])
        (self.home / ".oss").mkdir()
        (self.home / ".oss" / "config.json").write_text(json.dumps({"registry_url": "https://remembered.invalid"}))
        with mock.patch.dict(os.environ, {"OSS_REGISTRY_URL": f.url}):
            rc, _, err = self.join()
        self.assertEqual(rc, 1)
        self.assertIn("approved", err)           # reached the fake, not the remembered address
        self.assertIn("/v1/install/redeem", f.calls)
        self.assertEqual(redeem.registry_url(None), "https://remembered.invalid")

    def test_bad_code_formats_are_exit_2_without_a_request(self):
        f = self.fake()
        for bad in ("abc", "has space1", "x" * 129, "semi;colon", "ünicode1234"):
            with self.subTest(code=bad):
                rc, _, err = self.join("--registry-url", f.url, code=bad)
                self.assertEqual(rc, 2)
                self.assertIn("not an install code", err)
        self.assertEqual(f.calls, [])

    def test_code_with_daemon_config_is_a_usage_error(self):
        f = self.fake()
        rc, _, err = self.join("--registry-url", f.url, "--daemon-config", str(self.root / "b.json"))
        self.assertEqual(rc, 2)
        self.assertIn("cannot be combined", err)
        self.assertEqual(f.calls, [])

    def test_code_and_registry_url_are_hidden_from_help(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["join", "--help"])
        top = io.StringIO()
        with contextlib.redirect_stdout(top), self.assertRaises(SystemExit):
            cli.main(["--help"])
        for blob in (out.getvalue(), top.getvalue()):
            self.assertNotIn("--code", blob.replace("--code XXXX", ""))
            self.assertNotIn("registry-url", blob)


class DryRun(Base):
    def test_dry_run_never_calls_the_server_and_says_so(self):
        f = self.fake()
        before = tree(self.root)
        rc, out, err = self.join("--registry-url", f.url, "--dry-run")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(f.calls, [])
        self.assertIn("single-use", out)
        self.assertIn("NOT redeemed", out)
        self.assert_clean(before, out, err)

    def test_dry_run_still_validates_the_code(self):
        self.assertEqual(self.join("--registry-url", "https://x.invalid", "--dry-run", code="no")[0], 2)


class Redeem(Base):
    def run_join(self, f, *extra):
        before = tree(self.root)
        rc, out, err = self.join("--registry-url", f.url, *extra)
        self.assert_clean(before, out, err)
        return rc, out, err

    def test_each_redeem_error_has_a_message_exit_1_and_writes_nothing(self):
        cases = ((400, "rejected the request"), (403, "does not allow"), (404, "unknown code, or a code from another tenant"),
                 (410, "has expired"), (429, "too many attempts"), (503, "cannot start device sign-in"), (418, "unexpected answer 418"))
        for st, word in cases:
            with self.subTest(status=st):
                f = self.fake((st, {"error": "x"}))
                rc, out, err = self.run_join(f)
                self.assertEqual(rc, 1)
                self.assertIn(word, err)
                self.assertEqual(f.calls, ["/v1/install/redeem"])

    def test_409_shows_the_servers_text_for_used_versus_cap(self):
        for text in ("install code already used", "agent limit reached for this tenant"):
            with self.subTest(text=text):
                f = self.fake((409, {"error": text}))
                rc, _, err = self.run_join(f)
                self.assertEqual(rc, 1)
                self.assertIn(text, err)

    def test_server_text_cannot_inject_control_characters(self):
        f = self.fake((409, {"error": "bad\x1b[31m\nred" + "z" * 500}))
        _, _, err = self.run_join(f)
        self.assertNotIn("\x1b", err)
        self.assertLess(len(err), 700)

    def test_unreachable_registry_is_a_clear_error(self):
        f = self.fake()
        url = f.url
        f.close()
        before = tree(self.root)
        rc, _, err = self.join("--registry-url", url)
        self.assertEqual(rc, 1)
        self.assertIn("could not reach the registry", err)
        self.assertEqual(before, tree(self.root))

    def test_malformed_201_is_refused(self):
        f = self.fake((201, {"redeemed": True, "tenant": "t"}))
        rc, _, err = self.run_join(f)
        self.assertEqual(rc, 1)
        self.assertIn("not the expected device sign-in", err)

    def test_only_the_code_is_sent_to_redeem(self):
        f = self.fake(polls=[(410, {})])
        self.run_join(f)
        self.assertEqual(f.bodies[0], {"code": "exampleInstallCode1"})


class Poll(Base):
    def run_join(self, f, *extra):
        before = tree(self.root)
        rc, out, err = self.join("--registry-url", f.url, *extra)
        self.assert_clean(before, out, err)
        return rc, out, err

    def test_authorized_discards_the_token_and_exits_1_with_the_finish_message(self):
        f = self.fake(polls=[(200, {"state": "pending", "interval": 5}), (200, {"state": "authorized", "access_token": TOKEN, "expires_at": "x"})])
        rc, out, err = self.run_join(f)
        self.assertEqual(rc, 1)
        self.assertIn("A1B2C3D4E5", out)
        self.assertIn("https://console.example/activate", out)
        self.assertIn("approved, but this build cannot finish the join yet", err)
        self.assertIn("ONBOARD-02j", err)
        self.assertEqual(f.calls, ["/v1/install/redeem", "/v1/join/poll", "/v1/join/poll"])
        self.assertEqual(f.bodies[1], {"tenant": "qa-tenant", "device_id": "dev-1", "device_code": DEVCODE})
        self.assertEqual(self.sleeps, [5])
        self.assertNotIn("A1B2C3D4E5", err)

    def test_slow_down_backs_off_by_5_up_to_60(self):
        f = self.fake(polls=[(429, {"error": "slow_down"})] * 13 + [(200, {"state": "authorized", "access_token": TOKEN})])
        rc, _, _ = self.run_join(f)
        self.assertEqual(rc, 1)
        self.assertEqual(self.sleeps[:3], [10, 15, 20])
        self.assertEqual(max(self.sleeps), 60)
        self.assertEqual(self.sleeps[-1], 60)

    def test_server_raised_interval_is_honoured_and_never_lowered(self):
        f = self.fake(polls=[(200, {"state": "pending", "interval": 20}), (200, {"state": "pending", "interval": 5}),
                             (200, {"state": "authorized"})])
        self.run_join(f)
        self.assertEqual(self.sleeps, [20, 20])

    def test_each_poll_error_exits_1_with_a_message(self):
        cases = ((423, "locked"), (410, "expired before it was approved"), (409, "no longer available"),
                 (404, "does not know this device sign-in"), (400, "unexpected answer 400"))
        for st, word in cases:
            with self.subTest(status=st):
                f = self.fake(polls=[(st, {"error": "consumed"})])
                rc, _, err = self.run_join(f)
                self.assertEqual(rc, 1)
                self.assertIn(word, err)
                self.assertIn("nothing was written", err)

    def test_denied_in_the_console(self):
        f = self.fake(polls=[(200, {"state": "denied"})])
        rc, _, err = self.run_join(f)
        self.assertEqual(rc, 1)
        self.assertIn("denied in the console", err)

    def test_timeout_comes_from_expires_at(self):
        dev = {**DEVICE, "expires_at": self.clock[0] + 12}
        f = self.fake((201, {**REDEEMED, "device": dev}), polls=[(200, {"state": "pending"})])
        rc, _, err = self.run_join(f)
        self.assertEqual(rc, 1)
        self.assertIn("timed out waiting for approval", err)
        self.assertEqual(self.sleeps, [5, 5, 5])

    def test_timeout_is_capped_at_15_minutes_and_iso_expiry_is_read(self):
        dev = {**DEVICE, "expires_at": "2099-01-01T00:00:00Z"}
        f = self.fake((201, {**REDEEMED, "device": dev}), polls=[(200, {"state": "pending"})])
        rc, _, err = self.run_join(f)
        self.assertEqual(rc, 1)
        self.assertIn("timed out", err)
        self.assertLessEqual(sum(self.sleeps), redeem.MAX_WAIT + 5)

    def test_transient_5xx_is_retried_then_gives_up(self):
        f = self.fake(polls=[(503, {})])
        rc, _, err = self.run_join(f)
        self.assertEqual(rc, 1)
        self.assertIn("keeps failing", err)
        self.assertEqual(f.calls.count("/v1/join/poll"), redeem.TRANSIENT_RETRIES + 1)
        f2 = self.fake(polls=[(503, {}), (200, {"state": "authorized", "access_token": TOKEN})])
        self.assertIn("approved", self.run_join(f2)[2])

    def test_server_error_text_cannot_leak_a_token_into_output(self):
        f = self.fake(polls=[(409, {"error": "consumed", "access_token": TOKEN, "device_code": DEVCODE})])
        self.run_join(f)       # assert_clean checks stdout, stderr and every file

    def test_ctrl_c_while_waiting_is_a_clean_exit(self):
        f = self.fake(polls=[(200, {"state": "pending"})])
        with mock.patch.object(redeem, "_sleep", side_effect=KeyboardInterrupt):
            rc, _, err = self.join("--registry-url", f.url)
        self.assertEqual(rc, 130)
        self.assertIn("already redeemed", err)


if __name__ == "__main__":
    unittest.main()
