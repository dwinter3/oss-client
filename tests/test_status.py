"""Tests for `oss status` (--json, --compact, default, no-agents, daemon-down, help, and error paths)."""
import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import __version__, paths  # noqa: E402
from test_cli import Env  # noqa: E402


class StatusTests(Env):
    def join(self, harness, agent, *extra):
        return super().join(harness, agent, "--share-logs", "no", *extra)

    def test_status_json_with_running_daemon_and_multiple_agents(self):
        rc1, out1, err1 = self.join("opencode", "t-oc", "--session", "ses_1", "--workspace", str(self.root / "p1"))
        self.assertEqual(rc1, 0, out1 + err1)
        rc2, out2, err2 = self.join("claude", "t-cl", "--workspace", str(self.root / "p2"))
        self.assertEqual(rc2, 0, out2 + err2)

        rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual(set(data.keys()), {"version", "daemon", "agents"})
        self.assertEqual(data["version"], __version__)
        self.assertIs(data["daemon"]["running"], True)
        self.assertTrue(isinstance(data["daemon"]["version"], str) and len(data["daemon"]["version"]) > 0)
        self.assertEqual([a["name"] for a in data["agents"]], ["t-cl", "t-oc"])

        for ag in data["agents"]:
            self.assertEqual(set(ag.keys()), {"name", "harness", "state", "last_seen"})
            self.assertEqual(ag["state"], "online")
            self.assertIsInstance(ag["last_seen"], str)
            self.assertTrue(ag["last_seen"].endswith("Z"), ag["last_seen"])

        by_name = {a["name"]: a for a in data["agents"]}
        self.assertEqual(by_name["t-oc"]["harness"], "opencode")
        self.assertEqual(by_name["t-cl"]["harness"], "claude")

        # Acceptance: no absolute home path anywhere in status --json output
        for forbidden in (str(Path.home()), str(self.root), str(self.uhome), str(self.ossh)):
            self.assertNotIn(forbidden, out)

    def test_status_compact_one_line_per_agent(self):
        self.assertEqual(self.join("opencode", "t-a", "--session", "s1", "--workspace", str(self.root / "pa"))[0], 0)
        self.assertEqual(self.join("claude", "t-b", "--workspace", str(self.root / "pb"))[0], 0)

        rc, out, err = self.run_cli("status", "--compact")
        self.assertEqual(rc, 0, err)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        parts0 = lines[0].split("\t")
        parts1 = lines[1].split("\t")
        self.assertEqual(parts0[:3], ["t-a", "opencode", "online"])
        self.assertTrue(parts0[3].endswith("Z"))
        self.assertEqual(parts1[:3], ["t-b", "claude", "online"])
        self.assertTrue(parts1[3].endswith("Z"))
        self.assertNotIn(str(self.root), out)

    def test_status_default_mode_lists_joined_agents(self):
        self.assertEqual(self.join("opencode", "t-def", "--session", "s1", "--workspace", str(self.root / "pd"))[0], 0)
        rc, out, err = self.run_cli("status")
        self.assertEqual(rc, 0, err)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("t-def\topencode\tproject\t", lines[0])

    def test_status_no_agents_in_all_modes(self):
        rc_j, out_j, err_j = self.run_cli("status", "--json")
        self.assertEqual(rc_j, 0, err_j)
        data = json.loads(out_j)
        self.assertEqual(set(data.keys()), {"version", "daemon", "agents", "hint"})
        self.assertEqual(data["agents"], [])
        self.assertTrue(isinstance(data["hint"], str) and "oss join" in data["hint"])
        self.assertEqual(data["daemon"], {"running": False, "version": None})
        for forbidden in (str(Path.home()), str(self.root), str(self.uhome), str(self.ossh)):
            self.assertNotIn(forbidden, out_j)

        rc_c, out_c, err_c = self.run_cli("status", "--compact")
        self.assertEqual(rc_c, 0, err_c)
        self.assertIn("no agents", out_c.lower())
        self.assertEqual(len(out_c.strip().splitlines()), 1)

        rc_d, out_d, err_d = self.run_cli("status")
        self.assertEqual(rc_d, 0, err_d)
        self.assertIn("no agents", out_d.lower())

    def test_status_no_agents_detects_running_daemon_via_config(self):
        old = os.environ.get("OSS_DAEMON_CONFIG")
        os.environ["OSS_DAEMON_CONFIG"] = str(self.cfg)
        self.addCleanup(lambda: os.environ.pop("OSS_DAEMON_CONFIG", None) if old is None else os.environ.__setitem__("OSS_DAEMON_CONFIG", old))

        rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertIs(data["daemon"]["running"], True)
        self.assertTrue(data["daemon"]["version"])
        self.assertEqual(data["agents"], [])
        self.assertIn("hint", data)

    def test_status_when_daemon_is_down(self):
        self.assertEqual(self.join("opencode", "t-down", "--session", "s1", "--workspace", str(self.root / "pdown"))[0], 0)
        self.srv.close()
        os.unlink(self.root / "d.sock")

        rc_j, out_j, err_j = self.run_cli("status", "--json")
        self.assertEqual(rc_j, 0, err_j)
        data = json.loads(out_j)
        self.assertEqual(data["daemon"], {"running": False, "version": None})
        self.assertEqual(len(data["agents"]), 1)
        ag = data["agents"][0]
        self.assertEqual((ag["name"], ag["harness"], ag["state"], ag["last_seen"]), ("t-down", "opencode", "offline", None))

        rc_c, out_c, err_c = self.run_cli("status", "--compact")
        self.assertEqual(rc_c, 0, err_c)
        self.assertEqual(out_c.strip(), "t-down\topencode\toffline\t-")

    def test_status_distinguishes_offline_and_unloaded_agents(self):
        self.assertEqual(self.join("opencode", "t-off", "--session", "s1", "--workspace", str(self.root / "poff"))[0], 0)
        self.assertEqual(self.join("claude", "t-unl", "--workspace", str(self.root / "punl"))[0], 0)

        # Mark t-off's adapter unavailable and remove t-unl from daemon's loaded names
        aid_off = next(aid for aid, n in self.d.names.items() if n == "t-off")
        self.d.adapters[aid_off].available = lambda: False
        aid_unl = next(aid for aid, n in self.d.names.items() if n == "t-unl")
        del self.d.names[aid_unl]

        rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0, err)
        by_name = {a["name"]: a for a in json.loads(out)["agents"]}
        self.assertEqual(by_name["t-off"]["state"], "offline")
        self.assertEqual(by_name["t-unl"]["state"], "unloaded")

    def test_status_skips_corrupt_agent_json(self):
        self.assertEqual(self.join("opencode", "t-good", "--session", "s1", "--workspace", str(self.root / "pg"))[0], 0)
        bad_dir = paths.agent_dir("t-corrupt")
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "agent.json").write_text("{not valid json")

        rc, out, err = self.run_cli("status", "--json")
        self.assertEqual(rc, 0, err)
        data = json.loads(out)
        self.assertEqual([a["name"] for a in data["agents"]], ["t-good"])

    def test_status_json_and_compact_are_mutually_exclusive(self):
        rc, _out, err = self.run_cli("status", "--json", "--compact")
        self.assertNotEqual(rc, 0)
        self.assertIn("not allowed with", err)

    def test_status_help_documents_json_and_compact(self):
        rc, out, _err = self.run_cli("status", "--help")
        self.assertEqual(rc, 0)
        self.assertIn("--json", out)
        self.assertIn("--compact", out)
        self.assertIn("last_seen", out)
        self.assertIn("daemon", out)


if __name__ == "__main__":
    unittest.main()
