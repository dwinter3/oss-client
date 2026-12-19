"""GRM-05: with no agent joined, `oss status` and `oss doctor` say so plainly and point at `oss join`.
Exit codes: status 0 (informational); doctor 1 since GRM-74 (no agents is a warn and the next command is printed)."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import __version__  # noqa: E402
from test_cli import Env  # noqa: E402

STATUS_LINE = "No agents joined on this machine. Next: oss join --harness HARNESS --agent NAME"


class ZeroAgents(Env):
    def under_fake_home(self):
        old = {k: os.environ.get(k) for k in ("HOME", "OSS_HOME")}
        os.environ["HOME"], os.environ["OSS_HOME"] = str(self.uhome), str(self.uhome / ".oss")
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])

    def test_status_text_and_compact_say_it_plainly_exit_0(self):
        for argv in (("status",), ("status", "--compact")):
            rc, out, err = self.run_cli(*argv)
            self.assertEqual((rc, out.strip()), (0, STATUS_LINE), argv)
            self.assertNotIn("Traceback", err)      # (the fixture daemon's own log lines may land on stderr)

    def test_status_json_keeps_its_hint_field(self):
        rc, out, _ = self.run_cli("status", "--json")
        data = json.loads(out)
        self.assertEqual((rc, data["agents"]), (0, []))
        self.assertIn("oss join", data["hint"])

    def test_doctor_text_lists_checks_then_says_nothing_to_check_per_agent(self):
        self.under_fake_home()
        rc, out, err = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertNotIn("Traceback", err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], f"oss {__version__} home=~/.oss agents=none")
        for name in ("install version", "oss home", "managed venv", "shim", "PATH", "daemon config", "daemon socket", "hub", "joined agents", "harnesses found"):
            self.assertTrue(any(f"{name}:" in ln for ln in lines), name)
        self.assertIn("no agents joined; nothing to check per agent. Next: `oss join --harness HARNESS --agent NAME`", out)
        self.assertRegex(lines[-1], r"result: \d+ problem\(s\)")
        self.assertNotIn("FAIL", out)
        self.assertIn("claude", next(ln for ln in lines if "harnesses found" in ln))     # the fake harness binaries are on PATH

    def test_doctor_text_and_json_agree(self):
        self.under_fake_home()
        rc_t, out_t, _ = self.run_cli("doctor")
        rc_j, out_j, _ = self.run_cli("doctor", "--json")
        data = json.loads(out_j)
        self.assertEqual(rc_t, rc_j)
        self.assertEqual(rc_j, 1)
        self.assertIs(data["ok"], False)
        self.assertEqual(data["agents"], [])
        for c in data["checks"]:
            self.assertIn(f"{c['name']}: {c['detail']}", out_t)

    def test_home_is_redacted_in_text_and_json(self):
        self.under_fake_home()
        (self.uhome / ".oss").mkdir(exist_ok=True)
        _, out_t, _ = self.run_cli("doctor")
        _, out_j, _ = self.run_cli("doctor", "--json")
        for blob in (out_t, out_j):
            self.assertNotIn(str(self.uhome), blob)
            self.assertIn("~/.oss (exists)", blob)

    def test_remembered_daemon_config_is_shown_redacted(self):
        self.under_fake_home()
        (self.uhome / ".oss").mkdir()
        (self.uhome / ".oss" / "config.json").write_text(json.dumps({"daemon_config": str(self.uhome / "bridged.json")}))
        _, out, _ = self.run_cli("doctor")
        self.assertIn("daemon config: ~/bridged.json", out)

    def test_no_harness_on_path_is_reported_not_failed(self):
        self.under_fake_home()
        os.environ["PATH"] = "/nonexistent"
        rc, out, _ = self.run_cli("doctor")
        self.assertEqual(rc, 1)
        self.assertIn("harnesses found: none on PATH", out)

    def test_with_an_agent_the_output_has_no_zero_agent_text_and_keeps_its_shape(self):
        self.assertEqual(self.join("opencode", "t-one", "--session", "s", "--share-logs", "no", "--workspace", str(self.root / "p"))[0], 0)
        rc, out, _ = self.run_cli("doctor")
        self.assertNotIn("no agents joined", out)
        self.assertIn("agents=['t-one']", out)
        self.assertIn("oss doctor t-one", out)
        self.assertNotIn("harnesses found", out)
        self.assertNotIn("no agents joined", out)
        rc_j, out_j, _ = self.run_cli("doctor", "--json")
        data = json.loads(out_j)
        self.assertEqual(data["agents"], ["t-one"])
        self.assertTrue(data["checks"] and all(c.get("agent", "t-one") == "t-one" for c in data["checks"]))
        _, out_s, _ = self.run_cli("status")
        self.assertNotIn("no agents joined", out_s.lower())
        self.assertIn("t-one", out_s)


if __name__ == "__main__":
    unittest.main()
