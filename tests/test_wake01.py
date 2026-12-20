"""WAKE-01: the Claude channel shim names its agent without OSS_AGENT, survives daemon restarts, and surfaces every
message exactly once across shim restarts, daemon restarts and duplicate hub delivery. The "daemon" here is a fake
that does what the real one does to a channel agent (ClaudeChannel.inject / has / available, and the unix socket)."""
import contextlib, io, json, os, signal, socket, subprocess, sys, tempfile, threading, time, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged as b, launch, paths  # noqa: E402
from test_bridged import load_mcp  # noqa: E402
from test_cli import Env  # noqa: E402

SRV = Path(__file__).resolve().parents[1] / "oss" / "oss_mcp.py"
INIT = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})]


class Shim:
    """One oss_mcp.py channel process whose stdout events are collected by a reader thread."""
    def __init__(self, inbox, **env):
        self.ids, self.log = [], []
        self.p = subprocess.Popen([sys.executable, "-I", str(SRV)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True,
                                  env={**os.environ, "AB_CHANNEL_INBOX": str(inbox), "AB_CHANNEL_DELAY": "0", **env})
        self.p.stdin.write("\n".join(INIT) + "\n")
        self.p.stdin.flush()
        self.t = threading.Thread(target=self._read, daemon=True)
        self.t.start()

    def _read(self):
        for line in self.p.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("method") == "notifications/claude/channel":
                self.ids.append(e["params"]["meta"]["message_id"])

    def kill(self):
        self.p.send_signal(signal.SIGKILL)
        self.p.wait()
        self.t.join(5)
        self.p.stdin.close()
        self.p.stdout.close()
        self.p.stderr.close()


def wait_for(cond, secs=10):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def caught_up(inbox):
    """The shim has surfaced everything in the inbox and recorded it (cursor at EOF)."""
    cur = Path(str(inbox) + ".cursor")
    try:
        return cur.read_text().split(":")[:2] == [str(inbox.stat().st_ino), str(inbox.stat().st_size)]
    except OSError:
        return False


class InferAgentTests(Env):
    def setUp(self):
        try:
            self._cwd = os.getcwd()
        except OSError:   # an earlier test left the process in a deleted temp dir
            self._cwd = str(Path(__file__).resolve().parents[1])
        self.addCleanup(os.chdir, self._cwd)
        super().setUp()

    def agent(self, name, ws, channel=True):
        d = self.ossh / "agents" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "agent.json").write_text(json.dumps({"name": name, "harness": "claude", "channel": channel,
                                                  "workspace": str(ws), "inbox": str(d / "inbox.jsonl"),
                                                  "socket": "s", "token_file": "t"}))

    def test_unique_workspace_match_is_used_and_logged(self):
        ws = self.root / "ws"
        ws.mkdir()
        self.agent("alpha", ws)
        self.agent("beta", self.root / "other")
        self.assertEqual(launch.infer_agent(ws)[0], "alpha")
        (ws / "sub").mkdir()
        self.assertEqual(launch.infer_agent(ws / "sub"), ("alpha", "cwd is inside its workspace"))
        err, seen = io.StringIO(), {}
        os.environ.pop("OSS_AGENT", None)
        os.environ.pop("OSS_SHIM_NO_INFER", None)
        os.chdir(ws)
        from oss import oss_mcp
        with mock.patch.object(oss_mcp, "main", lambda argv: seen.setdefault("argv", argv) and 0), \
             mock.patch.object(launch, "resolve_env", lambda a: (seen.setdefault("agent", a) and {}, {"inbox": "x"})), \
             contextlib.redirect_stderr(err):
            launch.shim_main([])
        self.assertEqual(seen["agent"], "alpha")
        self.assertIn("OSS_AGENT is not set; using 'alpha'", err.getvalue())

    def test_explicit_env_wins_over_inference(self):
        ws = self.root / "ws"
        ws.mkdir()
        self.agent("alpha", ws)
        with mock.patch.dict(os.environ, {"OSS_AGENT": "beta"}), mock.patch.object(launch, "infer_agent") as inf, \
             mock.patch.object(launch, "resolve_env", side_effect=SystemExit(2)) as res:
            with self.assertRaises(SystemExit):
                launch.shim_main([])
        inf.assert_not_called()
        res.assert_called_once_with("beta")

    def test_ambiguous_none_and_non_channel_exit_with_a_clear_message(self):
        ws = self.root / "ws"
        ws.mkdir()
        self.agent("a1", ws)
        self.agent("a2", ws)
        self.agent("cx", self.root / "cx", channel=False)
        (self.root / "cx").mkdir()
        name, why = launch.infer_agent(ws)
        self.assertIsNone(name)
        self.assertIn("share this workspace (a1, a2)", why)
        self.assertIsNone(launch.infer_agent(self.root / "cx")[0])   # not a channel agent
        err = io.StringIO()
        os.environ.pop("OSS_AGENT", None)
        os.environ.pop("OSS_SHIM_NO_INFER", None)
        os.chdir(ws)
        with contextlib.redirect_stderr(err):
            self.assertEqual(launch.shim_main([]), 2)
        self.assertIn("cannot be inferred", err.getvalue())
        self.assertIn("oss run claude --agent", err.getvalue())

    def test_installer_probe_never_infers(self):
        ws = self.root / "ws"
        ws.mkdir()
        self.agent("alpha", ws)
        with mock.patch.dict(os.environ, {"OSS_AGENT": "", "OSS_SHIM_NO_INFER": "1"}):
            os.chdir(ws)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(launch.shim_main([]), 2)

    def test_doctor_flags_a_session_that_would_start_without_its_agent(self):
        ws = self.root / "wsd"
        self.assertEqual(self.join("claude", "t-dr", "--workspace", str(ws))[0], 0)
        rc, out, _ = self.run_cli("doctor", "--agent", "t-dr")
        self.assertIn("[note] OSS_AGENT at launch", out)
        self.agent("t-twin", ws)   # a second channel agent in the same workspace: bare `claude` cannot pick
        rc, out, _ = self.run_cli("doctor", "--agent", "t-dr")
        self.assertEqual(rc, 1, out)
        self.assertIn("[FAIL] OSS_AGENT at launch", out)
        self.assertIn("oss run claude --agent t-dr", out)


class ReconnectTests(unittest.TestCase):
    def test_daemon_call_backs_off_until_the_daemon_is_back(self):
        mcp = load_mcp()
        d = tempfile.mkdtemp()
        sock = os.path.join(d, "d.sock")

        def daemon_comes_back():
            time.sleep(0.8)
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(sock)
            srv.listen(1)
            c, _ = srv.accept()
            c.recv(4096)
            c.sendall(b'{"ok": true, "state": "sent", "hub_seq": 7}\n')
            c.close()
            srv.close()
        t = threading.Thread(target=daemon_comes_back)
        t.start()
        with mock.patch.dict(os.environ, {"AB_RECONNECT_BASE": "0.1", "AB_RECONNECT_TRIES": "8"}), \
             contextlib.redirect_stderr(io.StringIO()) as err:
            out = mcp.daemon_call({"op": "reply"}, sock)
        t.join()
        self.assertEqual(out["hub_seq"], 7)
        self.assertIn("daemon-reconnect", err.getvalue())

    def test_a_daemon_that_stays_down_fails_after_bounded_retries(self):
        mcp = load_mcp()
        slept = []
        with self.assertRaises(OSError), contextlib.redirect_stderr(io.StringIO()):
            mcp._connect("/nonexistent/none.sock", tries=4, base=0.5, cap=1.0, sleep=slept.append)
        self.assertEqual(slept, [0.5, 1.0, 1.0])   # exponential, capped, one fewer sleep than tries

    def test_a_request_is_never_resent_once_it_was_written(self):
        mcp = load_mcp()
        d = tempfile.mkdtemp()
        sock = os.path.join(d, "d.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(sock)
        srv.listen(5)
        got = []

        def drop():
            c, _ = srv.accept()
            got.append(c.recv(4096))
            c.close()   # the daemon dies after reading: empty answer
        t = threading.Thread(target=drop)
        t.start()
        self.assertEqual(mcp.daemon_call({"op": "send"}, sock), {})   # empty answer: reported, not retried
        t.join()
        srv.close()
        self.assertEqual(len(got), 1)


class ExactlyOnceTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.inbox = self.d / "bt.jsonl"
        self.chan = b.ClaudeChannel(self.inbox)
        self.shims = []

    def tearDown(self):
        for s in self.shims:
            if s.p.poll() is None:
                s.kill()

    def start(self):
        s = Shim(self.inbox)
        self.shims.append(s)
        return s

    def mid(self, i):
        return f"m{i:07d}"

    def test_daemon_reinject_and_duplicate_hub_delivery_queue_one_record(self):
        self.chan.inject("hello", self.mid(1))
        self.chan.inject("hello", self.mid(1))                       # duplicate hub delivery
        b.ClaudeChannel(self.inbox).inject("hello", self.mid(1))     # restarted daemon, fresh adapter object
        self.assertEqual(len(self.inbox.read_text().splitlines()), 1)

    def test_replaced_inbox_does_not_replay_what_was_already_surfaced(self):
        for i in range(3):
            self.chan.inject(f"msg {i}", self.mid(i))
        s = self.start()
        self.assertTrue(wait_for(lambda: len(s.ids) == 3 and caught_up(self.inbox)))
        s.kill()
        old = self.inbox.read_text()
        self.inbox.rename(self.d / "rotated")                        # new inode: cursor restarts at 0
        self.inbox.write_text(old + json.dumps(self.chan._record(self.mid(3), "msg 3", "")) + "\n")   # a signed one: an unsigned append is now (rightly) rejected
        s2 = self.start()
        self.assertTrue(wait_for(lambda: s2.ids == [self.mid(3)] and caught_up(self.inbox)))
        time.sleep(0.5)
        self.assertEqual(s2.ids, [self.mid(3)])

    def test_two_records_with_one_id_surface_once(self):
        with open(self.inbox, "a") as fh:   # a writer that is not ClaudeChannel (or a race) put the id in twice
            for _ in range(2):
                fh.write(json.dumps({"id": "m1", "text": "same"}) + "\n")
            fh.write(json.dumps({"id": "m2", "text": "other"}) + "\n")
        s = self.start()
        self.assertTrue(wait_for(lambda: caught_up(self.inbox)))
        self.assertEqual(s.ids, ["m1", "m2"])

    def test_seen_file_ignores_a_torn_last_line_and_is_compacted(self):
        mcp = load_mcp()
        p = str(self.d / "x.seen")
        Path(p).write_bytes(b"a\nb\nc")                              # "c" has no newline: torn
        self.assertEqual(mcp.SeenIds(p).ids, {"a", "b"})
        Path(p).write_text("".join(f"i{n}\n" for n in range(30)))
        s = mcp.SeenIds(p, keep=10)
        self.assertEqual(len(s.ids), 10)
        self.assertIn("i29", s)
        self.assertEqual(len(Path(p).read_text().split()), 10)

    def test_kill_and_restart_shim_and_daemon_twenty_messages(self):
        """20 messages while the shim is SIGKILLed and restarted three times and the daemon restarts (fresh adapter,
        re-delivering ids it is unsure about, plus duplicate hub deliveries). 20 surfaced, 0 duplicates, 0 lost."""
        surfaced = []
        total = 20
        sent = 0

        def daemon_delivers(n, daemon):
            nonlocal sent
            for _ in range(n):
                sent += 1
                daemon.inject(f"[ab:{self.mid(sent)} from lead]\nbody {sent}", self.mid(sent))
                if sent % 3 == 0:
                    daemon.inject("dup", self.mid(sent))                 # duplicate hub delivery
        daemon = self.chan
        for batch in (5, 4, 6, 5):
            s = self.start()
            daemon_delivers(batch, daemon)
            if sent == 9:                                                # daemon crash after a batch: new process
                daemon = b.ClaudeChannel(self.inbox)
                for k in range(1, sent + 1):                             # recovery re-asks for every id it is unsure of
                    daemon.inject("recovered", self.mid(k))
            self.assertTrue(wait_for(lambda: caught_up(self.inbox)), f"batch to {sent} not surfaced")
            self.assertTrue(daemon.available(), "live shim holds the lock while the daemon is restarting")
            s.kill()
            surfaced += s.ids
            self.assertFalse(daemon.available())
            if sent == 15:                                               # daemon sends while no shim is up: held in inbox
                daemon_delivers(0, daemon)
        self.assertEqual(sent, total)
        self.assertEqual(sorted(surfaced), [self.mid(i) for i in range(1, total + 1)])   # none lost, none twice
        self.assertEqual(len(surfaced), len(set(surfaced)))
        self.assertEqual(len(self.inbox.read_text().splitlines()), total)

    def test_mail_sent_while_no_shim_is_up_arrives_after_restart_once(self):
        s = self.start()
        self.chan.inject("one", "m1")
        self.assertTrue(wait_for(lambda: s.ids == ["m1"] and caught_up(self.inbox)))
        s.kill()
        for i in (2, 3, 4):
            self.chan.inject(f"gap {i}", f"m{i}")
        s2 = self.start()
        self.assertTrue(wait_for(lambda: s2.ids == ["m2", "m3", "m4"] and caught_up(self.inbox)))
        time.sleep(0.4)
        self.assertEqual(s2.ids, ["m2", "m3", "m4"])


if __name__ == "__main__":
    unittest.main()
