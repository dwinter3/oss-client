"""Regression, timeout/responsiveness, and soak tests for BRIDGE-LSOF-01 (LsofCache)."""
import contextlib
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _timing import assert_within  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bridged as b  # noqa: E402
import test_bridged as tb  # noqa: E402


class _FakeClock:
    def __init__(self, start=1000.0):
        self._lock = threading.Lock()
        self._t = float(start)

    def now(self):
        with self._lock:
            return self._t

    def advance(self, dt):
        with self._lock:
            self._t += float(dt)


class _R:
    def __init__(self, stdout="", rc=0):
        self.stdout, self.returncode, self.stderr = stdout, rc, ""


def _make_agy(home: Path, conv: str, pid: int, port: int, run, lsof_cache, lsof="/usr/sbin/lsof"):
    (home / "presence").mkdir(parents=True, exist_ok=True)
    (home / "daemon").mkdir(parents=True, exist_ok=True)
    agy_bin = home / "agy"
    if not agy_bin.exists():
        agy_bin.write_text("#!/bin/sh\n")
        agy_bin.chmod(0o700)
    (home / "presence" / f"{conv}.lock").write_text("")
    (home / "daemon" / f"cli_{port}.json").write_text(
        json.dumps({"pid": pid, "httpPort": port, "csrfToken": f"tok-{pid}", "subclientType": "cli"})
    )
    return b.AgyAgent(conv, agy=str(agy_bin), home=str(home), lsof=lsof, run=run, lsof_cache=lsof_cache)


def _sock_req(sock_path: Path, payload: dict, timeout=2.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        s.sendall(json.dumps(payload).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf)
    finally:
        s.close()


class LsofCacheTests(unittest.TestCase):
    def test_40_concurrent_presence_checks_same_path_singleflight_and_ttl_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            clock = _FakeClock()
            cache = b.LsofCache(ttl=30.0, timeout=5.0, max_concurrent=4, wait_timeout=1.0, now=clock.now)
            conv = "11111111-2222-3333-4444-555555555555"
            mu = threading.Lock()
            state = {"in_flight": 0, "max_in_flight": 0, "calls": 0, "holders": "4242\n"}
            in_lsof = threading.Event()
            release_lsof = threading.Event()

            def run(cmd, **kw):
                if cmd[0] == "/usr/sbin/lsof":
                    with mu:
                        state["calls"] += 1
                        state["in_flight"] += 1
                        state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
                    in_lsof.set()
                    release_lsof.wait(timeout=2.0)
                    with mu:
                        out = state["holders"]
                        state["in_flight"] -= 1
                    return _R(out, 0 if out else 1)
                return _R("")

            agent = _make_agy(home, conv, 4242, 61001, run, cache)
            barrier = threading.Barrier(40)
            results = []
            res_lock = threading.Lock()

            def worker():
                barrier.wait()
                ok = agent.available()
                with res_lock:
                    results.append(ok)

            threads = [threading.Thread(target=worker) for _ in range(40)]
            for t in threads:
                t.start()
            self.assertTrue(in_lsof.wait(timeout=2.0))
            time.sleep(0.05)  # give all 39 followers time to arrive while 1 lsof is in flight
            release_lsof.set()
            for t in threads:
                t.join(timeout=5.0)

            self.assertEqual(len(results), 40)
            self.assertTrue(all(results), "all 40 concurrent checks should observe online presence")
            self.assertEqual(state["calls"], 1, "singleflight must spawn exactly 1 lsof for same path")
            self.assertEqual(state["max_in_flight"], 1)
            self.assertEqual(cache.stats()["inflight"], 0)

            # Cached within 30s TTL: 20 more checks spawn 0 additional lsof children
            clock.advance(29.0)
            for _ in range(20):
                self.assertTrue(agent.available())
            self.assertEqual(state["calls"], 1)

            # After TTL expires, next check refreshes and observes updated offline state
            state["holders"] = ""
            clock.advance(2.0)
            self.assertFalse(agent.available())
            self.assertEqual(state["calls"], 2)

            # Stale-while-revalidate: after expiry, followers get stale value immediately while 1 refresh runs
            in_lsof.clear()
            release_lsof.clear()
            state["holders"] = "4242\n"
            clock.advance(31.0)
            swr_results = []
            t_leader = threading.Thread(target=lambda: swr_results.append(("leader", agent.available())))
            t_leader.start()
            self.assertTrue(in_lsof.wait(timeout=2.0))
            t_start = time.monotonic()
            for _ in range(10):
                self.assertFalse(agent.available())  # returns stale cached value without blocking
            assert_within(self, 0.2, time.monotonic() - t_start)
            self.assertEqual(state["calls"], 3)
            release_lsof.set()
            t_leader.join(timeout=2.0)
            self.assertEqual(swr_results, [("leader", True)])
            self.assertTrue(agent.available())

    def test_40_concurrent_presence_checks_different_paths_respect_global_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cap = 4
            cache = b.LsofCache(ttl=30.0, timeout=5.0, max_concurrent=cap, wait_timeout=2.0)
            mu = threading.Lock()
            per_path = {}
            max_per_path = {}
            total_in_flight = 0
            max_total = 0
            total_calls = 0

            def run(cmd, **kw):
                nonlocal total_in_flight, max_total, total_calls
                if cmd[0] == "/usr/sbin/lsof":
                    path = cmd[-1]
                    with mu:
                        total_calls += 1
                        total_in_flight += 1
                        max_total = max(max_total, total_in_flight)
                        per_path[path] = per_path.get(path, 0) + 1
                        max_per_path[path] = max(max_per_path.get(path, 0), per_path[path])
                    time.sleep(0.01)
                    with mu:
                        total_in_flight -= 1
                        per_path[path] -= 1
                    # Extract pid index from uuid last segment
                    stem = Path(path).stem
                    pid = 5000 + int(stem.rsplit("-", 1)[-1])
                    return _R(f"{pid}\n", 0)
                return _R("")

            agents = []
            for i in range(40):
                conv = f"00000000-0000-0000-0000-{i:012d}"
                agents.append(_make_agy(home, conv, 5000 + i, 61100 + i, run, cache))

            barrier = threading.Barrier(40)
            outcomes = [None] * 40

            def worker(idx):
                barrier.wait()
                outcomes[idx] = agents[idx].available()

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

            self.assertTrue(all(outcomes), f"all 40 distinct agents should be available: {outcomes}")
            self.assertEqual(total_calls, 40)
            self.assertLessEqual(max_total, cap, f"exceeded global cap {cap}: saw {max_total}")
            self.assertTrue(all(v == 1 for v in max_per_path.values()), max_per_path)
            self.assertEqual(cache.stats()["inflight"], 0)

    def test_slow_or_hung_lsof_times_out_and_socket_ops_answer_within_1s(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "agy-home"
            sock_path = root / "bridged.sock"
            # Real executable fake lsof that hangs for 30s until killed by subprocess timeout
            hung_lsof = root / "hung_lsof.py"
            hung_lsof.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
            hung_lsof.chmod(stat.S_IRWXU)

            cache = b.LsofCache(ttl=30.0, timeout=0.35, max_concurrent=2, wait_timeout=0.15)
            conv = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

            def run_real_lsof(cmd, **kw):
                if cmd[0] == str(hung_lsof):
                    return subprocess.run(cmd, **kw)
                return _R("")

            agent = _make_agy(home, conv, 7777, 61900, run_real_lsof, cache, lsof=str(hung_lsof))

            # Minimal Daemon wired to serve_socket with this agent
            api = tb.FakeApi()
            api.put("m-test-1", agent="ag_hung", state="delivered", to="bt-hung")
            sqs = tb.FakeSqs()
            ledger = b.Ledger(root / "ledger.db")
            self.addCleanup(ledger.db.close)
            ledger.db.execute(
                "INSERT INTO deliveries(id, agent_id, state, attempts, adapter, updated) VALUES(?,?,?,?,?,?)",
                ("m-test-1", "ag_hung", "done", 1, "agy", time.time()),
            )
            daemon = b.Daemon(sqs, api, ledger, {"ag_hung": agent}, "dwinter", names={"ag_hung": "bt-hung"})
            self.addCleanup(daemon.replies.db.close)
            srv = b.serve_socket(daemon, sock_path)
            self.addCleanup(srv.close)

            # Kick off a presence check that invokes the hung fake lsof child
            stderr = io.StringIO()
            bg_done = threading.Event()
            bg_result = []

            def bg_probe():
                bg_result.append(agent.available())
                bg_done.set()

            with contextlib.redirect_stderr(stderr):
                t = threading.Thread(target=bg_probe, daemon=True)
                t.start()
                # Wait briefly until lsof is actively in flight
                deadline = time.monotonic() + 1.0
                while cache.stats()["inflight"] == 0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(cache.stats()["inflight"], 1, "hung lsof should be in flight")

                # While lsof is hung, socket ops (hello, status, reply) must all answer within < 1 s
                t0 = time.monotonic()
                r_hello = _sock_req(sock_path, {"op": "hello"})
                dt_hello = time.monotonic() - t0
                self.assertTrue(r_hello["ok"])
                assert_within(self, 1.0, dt_hello)

                t1 = time.monotonic()
                r_status = _sock_req(sock_path, {"op": "status"})
                dt_status = time.monotonic() - t1
                self.assertTrue(r_status["ok"])
                assert_within(self, 1.0, dt_status)

                t2 = time.monotonic()
                r_reply = _sock_req(sock_path, {"op": "reply", "id": "m-test-1", "message": "still responsive"})
                dt_reply = time.monotonic() - t2
                self.assertTrue(r_reply["ok"])
                assert_within(self, 1.0, dt_reply)

                # Hung lsof must time out promptly (0.35s) rather than hanging for 30s
                self.assertTrue(bg_done.wait(timeout=2.0), "hung lsof did not time out")
                self.assertEqual(bg_result, [False])
                self.assertEqual(cache.stats()["inflight"], 0)
            self.assertIn("lsof-timeout", stderr.getvalue())

    def test_claude_channel_holders_uses_lsof_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox.jsonl"
            Path(str(inbox) + ".lock").write_text("")
            cache = b.LsofCache(ttl=30.0, timeout=5.0, max_concurrent=4)
            calls = []

            def run(cmd, **kw):
                calls.append(cmd)
                return _R("9999\n", 0)

            ch = b.ClaudeChannel(inbox, run=run, lsof_cache=cache)
            barrier = threading.Barrier(20)
            out = []
            mu = threading.Lock()

            def worker():
                barrier.wait()
                h = ch._holders()
                with mu:
                    out.append(h)

            threads = [threading.Thread(target=worker) for _ in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            self.assertEqual(len(out), 20)
            self.assertTrue(all(h == [9999] for h in out))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][:3], ["/usr/sbin/lsof", "-t", "--"])

    def test_soak_2000_checks_bounded_children_and_no_leak(self):
        clock = _FakeClock()
        cap = 4
        max_entries = 128
        cache = b.LsofCache(ttl=30.0, timeout=1.0, max_concurrent=cap, wait_timeout=1.0,
                            max_entries=max_entries, now=clock.now)
        mu = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        per_path = {}
        max_per_path = 0
        total_spawns = 0

        def run(cmd, **kw):
            nonlocal in_flight, max_in_flight, max_per_path, total_spawns
            path = cmd[-1]
            with mu:
                total_spawns += 1
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                per_path[path] = per_path.get(path, 0) + 1
                max_per_path = max(max_per_path, per_path[path])
                spawn_n = total_spawns
            if spawn_n % 50 == 0:
                with mu:
                    in_flight -= 1
                    per_path[path] -= 1
                raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 1.0))
            time.sleep(0.0005)
            with mu:
                in_flight -= 1
                per_path[path] -= 1
            return _R("1234\n", 0)

        # 20 threads x 100 checks = 2,000 checks across 500 distinct paths (with periodic TTL advances)
        errors = []
        err_lock = threading.Lock()

        def worker(tid):
            try:
                for i in range(100):
                    idx = (tid * 37 + i * 7) % 500
                    if i % 25 == 0:
                        clock.advance(5.0)
                    r = cache.query(run, "/usr/sbin/lsof", f"/fake/lock-{idx}.lock")
                    if not isinstance(r.stdout, str):
                        raise AssertionError(f"bad stdout: {r.stdout!r}")
            except Exception as e:  # noqa: BLE001
                with err_lock:
                    errors.append(e)

        with contextlib.redirect_stderr(io.StringIO()):
            threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)

        self.assertEqual(errors, [])
        self.assertLessEqual(max_in_flight, cap, f"global cap violated: {max_in_flight} > {cap}")
        self.assertLessEqual(max_per_path, 1, f"per-path singleflight violated: {max_per_path}")
        self.assertEqual(in_flight, 0)
        stats = cache.stats()
        self.assertEqual(stats["inflight"], 0)
        self.assertLessEqual(stats["entries"], max_entries, f"cache leaked entries: {stats}")
        # Verify zero semaphore permits leaked: all `cap` permits are acquirable immediately
        acquired = 0
        for _ in range(cap):
            if cache._sem.acquire(blocking=False):
                acquired += 1
        for _ in range(acquired):
            cache._sem.release()
        self.assertEqual(acquired, cap, f"semaphore permit leak: only {acquired}/{cap} available")

    def test_stale_value_expires_after_max_stale_when_lsof_keeps_failing(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            clock = _FakeClock(start=1000.0)
            cache = b.LsofCache(ttl=30.0, timeout=1.0, max_concurrent=4, error_ttl=5.0,
                                max_stale=60.0, now=clock.now)
            conv = "22222222-3333-4444-5555-666666666666"
            mode = {"fail": False}

            def run(cmd, **kw):
                if cmd[0] == "/usr/sbin/lsof":
                    if mode["fail"]:
                        raise subprocess.TimeoutExpired(cmd, kw.get("timeout", 1.0))
                    return _R("4242\n", 0)
                return _R("")

            agent = _make_agy(home, conv, 4242, 61022, run, cache)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                # t=0: fresh online read
                self.assertTrue(agent.available())

                # Start failing lsof: stale value stays valid up to max_stale (60s)
                mode["fail"] = True
                clock.advance(31.0)  # age 31s <= 60s
                self.assertTrue(agent.available())
                clock.advance(20.0)  # age 51s <= 60s
                self.assertTrue(agent.available())

                # Past max_stale (age 61s > 60s): stale value expires -> offline, logs lsof-stale-expired
                clock.advance(10.0)  # age 61s > 60s
                self.assertFalse(agent.available())
                clock.advance(10.0)  # age 71s > 60s: stays offline while lsof keeps failing
                self.assertFalse(agent.available())

                # Once lsof recovers, agent comes back online on next refresh
                mode["fail"] = False
                clock.advance(6.0)
                self.assertTrue(agent.available())

            logs = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
            expired = [r for r in logs if r.get("event") == "lsof-stale-expired"]
            self.assertEqual(len(expired), 1, logs)
            self.assertGreater(expired[0]["age_s"], 60.0)
            self.assertEqual(expired[0]["max_stale_s"], 60.0)

    def test_cold_waiter_timeout_logs_rate_limited_with_redacted_home_path(self):
        clock = _FakeClock(start=2000.0)
        cache = b.LsofCache(ttl=30.0, timeout=2.0, max_concurrent=4, wait_timeout=0.05,
                            wait_log_interval=30.0, now=clock.now)
        home_dir = os.path.expanduser("~")
        target_path = os.path.join(home_dir, ".gemini", "antigravity-cli", "presence", "fake-wait-test.lock")
        entered = threading.Event()
        release = threading.Event()

        def slow_run(cmd, **kw):
            entered.set()
            release.wait(timeout=2.0)
            return _R("4242\n", 0)

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            leader = threading.Thread(target=lambda: cache.query(slow_run, "/usr/sbin/lsof", target_path))
            leader.start()
            self.assertTrue(entered.wait(timeout=1.0))

            # 8 concurrent cold waiters time out waiting -> all get "" and log is rate-limited to 1 line
            waiter_out = []
            mu = threading.Lock()
            barrier = threading.Barrier(8)

            def waiter():
                barrier.wait()
                r = cache.query(slow_run, "/usr/sbin/lsof", target_path)
                with mu:
                    waiter_out.append(r.stdout)

            ws = [threading.Thread(target=waiter) for _ in range(8)]
            for t in ws:
                t.start()
            for t in ws:
                t.join(timeout=2.0)

            self.assertEqual(waiter_out, [""] * 8)
            logs1 = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
            wt1 = [r for r in logs1 if r.get("event") == "lsof-wait-timeout"]
            self.assertEqual(len(wt1), 1, logs1)
            self.assertTrue(wt1[0]["path"].startswith("~/"), wt1[0]["path"])
            self.assertNotIn(home_dir, wt1[0]["path"])
            self.assertEqual(wt1[0]["suppressed"], 0)

            # After wait_log_interval elapses, next timed-out waiter logs once with suppressed count
            clock.advance(31.0)
            r_again = cache.query(slow_run, "/usr/sbin/lsof", target_path)
            self.assertEqual(r_again.stdout, "")
            release.set()
            leader.join(timeout=2.0)

        logs2 = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
        wt2 = [r for r in logs2 if r.get("event") == "lsof-wait-timeout"]
        self.assertEqual(len(wt2), 2, logs2)
        self.assertEqual(wt2[1]["suppressed"], 7)


if __name__ == "__main__":
    unittest.main()
