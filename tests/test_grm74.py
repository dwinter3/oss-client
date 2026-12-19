"""GRM-74 / GRM-13: doctor always runs its checks (ok/warn/fail, exit 0 only when all ok); oss whoami; oss who pointer."""
import json, os, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import __version__, paths  # noqa: E402
from test_cli import Env  # noqa: E402

NAMES = ["install version", "oss home", "managed venv", "shim", "PATH", "daemon config", "daemon socket", "hub", "joined agents"]


class Doctor(Env):
    def jdoc(self, *extra):
        rc, out, err = self.run_cli("doctor", "--json", *extra)
        return rc, json.loads(out), err

    def isolated(self):
        """Zero-agent run in a fresh OSS_HOME with no remembered daemon config."""
        h = self.root / "bare"
        h.mkdir()
        os.environ["OSS_HOME"] = str(h)
        os.environ.pop("OSS_DAEMON_CONFIG", None)

    def test_no_agents_lists_every_check_exits_1_and_names_the_next_command(self):
        self.isolated()
        rc, d, _ = self.jdoc()
        self.assertEqual(rc, 1)
        self.assertEqual([c["name"] for c in d["checks"]][:9], NAMES)
        self.assertEqual(set(d), {"version", "home", "agents", "checks", "ok"})
        self.assertEqual((d["agents"], d["ok"]), ([], False))
        for c in d["checks"]:
            self.assertEqual(set(c), {"name", "status", "ok", "detail"})
            self.assertIn(c["status"], ("ok", "warn", "fail"))
            self.assertEqual(c["ok"], c["status"] == "ok")
        joined = next(c for c in d["checks"] if c["name"] == "joined agents")
        self.assertEqual(joined["status"], "warn")
        self.assertIn("oss join --harness HARNESS --agent NAME", joined["detail"])
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("[WARN] joined agents", out)
        self.assertIn("result: ", out)

    def test_healthy_agent_exit_0_all_ok(self):
        self.assertEqual(self.join("opencode", "t-h", "--share-logs", "no", "--session", "s", "--workspace", str(self.root / "w"))[0], 0)
        rc, d, err = self.jdoc()
        self.assertEqual(rc, 0, err + json.dumps([c for c in d["checks"] if c["status"] != "ok"]))
        self.assertIs(d["ok"], True)
        names = [c["name"] for c in d["checks"] if "agent" not in c]
        self.assertEqual(names, ["install version", "oss home", "managed venv", "shim", "PATH", "joined agents"])
        self.assertIn("t-h (opencode)", next(c for c in d["checks"] if c["name"] == "joined agents")["detail"])
        self.assertTrue(any(c.get("agent") == "t-h" and c["name"] == "binding" and c["status"] == "ok" for c in d["checks"]))

    def test_dead_daemon_with_an_agent_is_a_failure(self):
        self.assertEqual(self.join("opencode", "t-d", "--share-logs", "no", "--session", "s", "--workspace", str(self.root / "w"))[0], 0)
        self.srv.close()
        os.unlink(self.root / "d.sock") if (self.root / "d.sock").exists() else None
        rc, d, _ = self.jdoc()
        self.assertEqual(rc, 1)
        bad = [c for c in d["checks"] if c["status"] == "fail"]
        self.assertTrue(any(c["name"] == "daemon socket" for c in bad), bad)

    def test_no_agents_and_dead_daemon_is_only_a_warn(self):
        self.isolated()
        (self.root / "bare" / "config.json").write_text(json.dumps({"daemon_config": str(self.cfg)}))
        self.srv.close()
        # on Linux, closing the listener does not wake a thread blocked in accept(), so the fake daemon can still answer;
        # removing the socket path makes it unreachable on every platform (as test_dead_daemon_with_an_agent_is_a_failure does)
        os.unlink(self.root / "d.sock") if (self.root / "d.sock").exists() else None
        rc, d, _ = self.jdoc()
        by = {c["name"]: c for c in d["checks"]}
        self.assertEqual(by["daemon config"]["status"], "ok")
        self.assertEqual(by["daemon socket"]["status"], "warn")
        self.assertNotIn("fail", {c["status"] for c in d["checks"]})
        self.assertEqual(rc, 1)

    def test_missing_config_file_fails_and_lists_the_rest_as_skipped(self):
        self.isolated()
        gone = self.root / "nope.json"
        (self.root / "bare" / "config.json").write_text(json.dumps({"daemon_config": str(gone)}))
        rc, d, _ = self.jdoc()
        by = {c["name"]: c for c in d["checks"]}
        self.assertEqual(by["daemon config"]["status"], "fail")
        self.assertIn("file not found", by["daemon config"]["detail"])
        self.assertTrue(by["daemon socket"]["detail"].startswith("skipped"))
        self.assertEqual(rc, 1)

    def test_hub_unreachable_never_prints_the_key(self):
        self.isolated()
        (self.root / "bare" / "config.json").write_text(json.dumps({"daemon_config": str(self.cfg)}))
        from oss import bridged
        orig = bridged.Api.policy
        bridged.Api.policy = lambda s: (_ for _ in ()).throw(OSError("boom not-a-real-key"))
        self.addCleanup(lambda: setattr(bridged.Api, "policy", orig))
        rc, out, _ = self.run_cli("doctor", "--json")
        self.assertNotIn("not-a-real-key", out)
        hub = next(c for c in json.loads(out)["checks"] if c["name"] == "hub")
        self.assertEqual(hub["status"], "warn")

    def test_help_documents_the_exit_codes(self):
        _, out, _ = self.run_cli("doctor", "--help")
        for w in ("Exit codes", "0 only when every check is ok", "1 on any warn or fail", "status"):
            self.assertIn(w, " ".join(out.split()))
        _, top, _ = self.run_cli("--help")
        self.assertIn("exit 0 only when every check is ok", " ".join(top.split()))


class Whoami(Env):
    def test_zero_agents(self):
        rc, out, _ = self.run_cli("whoami")
        self.assertEqual((rc, out.strip()), (0, "No agents joined on this machine. Next: oss join --harness HARNESS --agent NAME"))
        rc, out, _ = self.run_cli("whoami", "--json")
        self.assertEqual((rc, json.loads(out)["agents"]), (0, []))

    def test_two_agents_show_identity_and_no_token(self):
        for n, h in (("t-a", "opencode"), ("t-b", "claude")):
            extra = ("--session", "s") if h == "opencode" else ()
            self.assertEqual(self.join(h, n, "--share-logs", "no", *extra, "--workspace", str(self.root / n))[0], 0)
        rc, out, _ = self.run_cli("whoami")
        self.assertEqual(rc, 0)
        lines = out.strip().splitlines()
        self.assertEqual([ln.split("\t")[0] for ln in lines], ["t-a", "t-b"])
        rc, j, _ = self.run_cli("whoami", "--json")
        rows = json.loads(j)["agents"]
        self.assertEqual([r["agent"] for r in rows], ["t-a", "t-b"])
        for r in rows:
            self.assertTrue(r["bound"] and r["agent_id"].startswith("ag_"), r)
            self.assertEqual(set(r), {"agent", "harness", "agent_id", "generation", "tenant", "hub", "bound"})
        secrets = [(self.root / "hubkey").read_text()] + [(paths.agent_dir(n) / "token").read_text().strip() for n in ("t-a", "t-b")
                                                           if (paths.agent_dir(n) / "token").exists()]
        for s in secrets:
            self.assertTrue(s)
            self.assertNotIn(s, out + j)
        self.assertNotIn("token", j.lower().replace("no token", ""))

    def test_help(self):
        _, out, _ = self.run_cli("whoami", "--help")
        for w in ("no token is shown", "--json"):
            self.assertIn(w, " ".join(out.split()))
        _, top, _ = self.run_cli("--help")
        self.assertIn("whoami  [--json]", top)


class Who(Env):
    def test_who_points_at_the_console_and_exits_2(self):
        rc, out, err = self.run_cli("who")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("https://live.opensubspace.dev", err)
        self.assertIn("agents list", err)
        _, h, _ = self.run_cli("who", "--help")
        self.assertIn("exits 2", h)


if __name__ == "__main__":
    unittest.main()
