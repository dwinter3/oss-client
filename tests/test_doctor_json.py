"""GRM-06: `oss doctor --json` emits valid JSON with zero or more agents and matches `oss status --json` conventions."""
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import __version__, paths  # noqa: E402
from test_cli import Env  # noqa: E402


class DoctorJsonTests(Env):
    def join(self, harness, agent, *extra):
        return super().join(harness, agent, "--share-logs", "no", *extra)

    def test_doctor_json_with_zero_agents_and_home_redacted(self):
        # Place OSS_HOME under mocked HOME so home redacts to "~/.oss"
        old_home = os.environ.get("HOME")
        old_oss = os.environ.get("OSS_HOME")
        fake_home = self.uhome
        os.environ["HOME"] = str(fake_home)
        os.environ["OSS_HOME"] = str(fake_home / ".oss")
        self.addCleanup(lambda: (
            os.environ.__setitem__("HOME", old_home) if old_home is not None else os.environ.pop("HOME", None),
            os.environ.__setitem__("OSS_HOME", old_oss) if old_oss is not None else os.environ.pop("OSS_HOME", None),
        ))

        rc_plain, out_plain, err_plain = self.run_cli("doctor")
        rc_json, out_json, err_json = self.run_cli("doctor", "--json")

        self.assertEqual(rc_json, rc_plain)
        self.assertEqual(rc_json, 1, err_json)   # GRM-74: no agents is a warn, so exit 1
        self.assertEqual(err_json, "")
        self.assertIn("agents=none", out_plain)

        data = json.loads(out_json)
        self.assertEqual(set(data.keys()), {"version", "home", "agents", "checks", "ok"})
        self.assertEqual(data["version"], __version__)
        self.assertEqual(data["home"], "~/.oss")
        self.assertEqual(data["agents"], [])
        # GRM-74: zero agents still runs every machine-level check; none is a hard failure, joined agents warns
        self.assertEqual([c["name"] for c in data["checks"]],
                         ["install version", "oss home", "managed venv", "shim", "PATH", "daemon config", "daemon socket", "hub",
                          "joined agents", "harnesses found"])
        self.assertNotIn("fail", [c["status"] for c in data["checks"]])
        self.assertIn("oss join --harness", next(c for c in data["checks"] if c["name"] == "joined agents")["detail"])
        self.assertIs(data["ok"], False)
        self.assertNotIn(str(fake_home), out_json)
        self.assertNotIn(str(fake_home.resolve()), out_json)

    def test_doctor_json_with_one_healthy_agent_matches_plain_exit_code(self):
        rc_j, out_j, err_j = self.join("opencode", "t-doc", "--session", "ses_doc", "--workspace", str(self.root / "pdoc"))
        self.assertEqual(rc_j, 0, out_j + err_j)

        rc_plain, _out_plain, _err_plain = self.run_cli("doctor")
        rc_json, out_json, err_json = self.run_cli("doctor", "--json")
        self.assertEqual(rc_json, rc_plain)
        self.assertEqual(rc_json, 0, err_json)
        self.assertEqual(err_json, "")

        data = json.loads(out_json)
        self.assertEqual(set(data.keys()), {"version", "home", "agents", "checks", "ok"})
        self.assertEqual(data["version"], __version__)
        self.assertEqual(data["agents"], ["t-doc"])
        self.assertIs(data["ok"], True)
        self.assertGreater(len(data["checks"]), 0)
        for chk in data["checks"]:
            self.assertTrue({"name", "status", "ok", "detail"}.issubset(chk.keys()), chk)
            self.assertIsInstance(chk["name"], str)
            self.assertIsInstance(chk["ok"], bool)
            self.assertIsInstance(chk["detail"], str)
            self.assertIs(chk["ok"], True, chk)

        # Single-agent `--agent ... --json` emits the same JSON object schema
        rc_one, out_one, err_one = self.run_cli("doctor", "--agent", "t-doc", "--json")
        self.assertEqual(rc_one, 0, err_one)
        one = json.loads(out_one)
        self.assertEqual(set(one.keys()), {"version", "home", "agents", "checks", "ok"})
        self.assertEqual(one["agents"], ["t-doc"])
        self.assertIs(one["ok"], True)
        for chk in one["checks"]:
            self.assertEqual(set(chk.keys()), {"name", "status", "ok", "detail"})

    def test_doctor_json_with_failing_agent_matches_nonzero_exit_code(self):
        rc_j, out_j, err_j = self.join("opencode", "t-bad", "--session", "ses_bad", "--workspace", str(self.root / "pbad"))
        self.assertEqual(rc_j, 0, out_j + err_j)
        os.chmod(paths.agent_dir("t-bad") / "token", 0o644)

        rc_plain, _out_plain, _err_plain = self.run_cli("doctor")
        rc_json, out_json, err_json = self.run_cli("doctor", "--json")
        self.assertEqual(rc_plain, 1)
        self.assertEqual(rc_json, rc_plain, err_json)

        data = json.loads(out_json)
        self.assertIs(data["ok"], False)
        self.assertEqual(data["agents"], ["t-bad"])
        failed = [c for c in data["checks"] if not c["ok"]]
        self.assertTrue(any(c["name"] == "token file" for c in failed), failed)

    def test_doctor_json_and_status_json_are_consistent(self):
        # Zero agents: both emit valid JSON with matching version and empty agents list
        rc_d0, out_d0, err_d0 = self.run_cli("doctor", "--json")
        rc_s0, out_s0, err_s0 = self.run_cli("status", "--json")
        self.assertEqual((rc_d0, rc_s0), (1, 0), err_d0 + err_s0)
        d0, s0 = json.loads(out_d0), json.loads(out_s0)
        self.assertEqual(d0["version"], s0["version"])
        self.assertEqual(d0["agents"], [])
        self.assertEqual(s0["agents"], [])

        # One agent: both emit valid JSON listing the same agent
        self.assertEqual(self.join("opencode", "t-both", "--session", "ses_b", "--workspace", str(self.root / "pboth"))[0], 0)
        rc_d1, out_d1, err_d1 = self.run_cli("doctor", "--json")
        rc_s1, out_s1, err_s1 = self.run_cli("status", "--json")
        self.assertEqual((rc_d1, rc_s1), (0, 0), err_d1 + err_s1)
        d1, s1 = json.loads(out_d1), json.loads(out_s1)
        self.assertEqual(d1["agents"], [a["name"] for a in s1["agents"]])


if __name__ == "__main__":
    unittest.main()
