"""GRM-81: nothing joined is exit 1 in text and JSON, and a positional name is usage, not a doctor header."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class Grm81(Env):
    def test_nothing_joined_exits_1_in_text_and_json_and_names_join(self):
        rc_t, out_t, err_t = self.run_cli("doctor")
        rc_j, out_j, err_j = self.run_cli("doctor", "--json")
        self.assertEqual(err_t, "")
        self.assertEqual(err_j, "")
        self.assertEqual(rc_t, rc_j)
        self.assertEqual(rc_t, 1)
        self.assertIn("Next: `oss join --harness HARNESS --agent NAME`", out_t)
        data = json.loads(out_j)
        self.assertEqual(set(data), {"version", "home", "agents", "checks", "ok"})
        self.assertEqual(data["agents"], [])
        self.assertIs(data["ok"], False)
        joined = next(c for c in data["checks"] if c["name"] == "joined agents")
        self.assertEqual(joined["status"], "warn")
        self.assertIn("oss join --harness HARNESS --agent NAME", joined["detail"])

    def test_joined_and_healthy_exits_0_in_text_and_json(self):
        rc, out, err = self.join("opencode", "t-h", "--share-logs", "no", "--session", "s",
                                 "--workspace", str(self.root / "w"))
        self.assertEqual(rc, 0, out + err)
        rc_t, out_t, err_t = self.run_cli("doctor")
        rc_j, out_j, err_j = self.run_cli("doctor", "--json")
        self.assertEqual(err_t, "")
        self.assertEqual(err_j, "")
        self.assertEqual(rc_t, rc_j)
        self.assertEqual(rc_t, 0, out_t + out_j)
        self.assertIn("result: green", out_t)
        data = json.loads(out_j)
        self.assertEqual(set(data), {"version", "home", "agents", "checks", "ok"})
        self.assertIs(data["ok"], True)
        self.assertEqual(data["agents"], ["t-h"])

    def test_missing_agent_exits_1_and_a_positional_name_is_usage(self):
        rc_t, out_t, err_t = self.run_cli("doctor", "--agent", "sunny")
        rc_j, out_j, err_j = self.run_cli("doctor", "--agent", "sunny", "--json")
        self.assertEqual(err_t, "")
        self.assertEqual(err_j, "")
        self.assertEqual((rc_t, rc_j), (1, 1))
        self.assertIn("oss doctor sunny", out_t)
        self.assertIn("no agent.json", out_t)
        data = json.loads(out_j)
        self.assertEqual(set(data), {"version", "home", "agents", "checks", "ok"})
        self.assertIs(data["ok"], False)
        self.assertEqual(data["agents"], ["sunny"])
        self.assertIn("no agent.json", data["checks"][0]["detail"])

        rc, out, err = self.run_cli("doctor", "sunny")
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertNotIn("oss doctor sunny", err)
        self.assertIn("usage: oss doctor [-h] [--agent AGENT] [--json]", err)
        self.assertIn("did you mean `oss doctor --agent sunny`?", err)

    def test_help_and_readme_match_the_contract(self):
        _, doctor_help, _ = self.run_cli("doctor", "--help")
        self.assertIn("usage: oss doctor [-h] [--agent AGENT] [--json]", doctor_help)
        doctor_flat = " ".join(doctor_help.split())
        self.assertIn("including no agents joined yet, which prints the next command", doctor_flat)
        _, top, _ = self.run_cli("--help")
        flat = " ".join(top.split())
        self.assertIn("doctor [--agent NAME] [--json]", flat)
        self.assertIn("exit 0 only when every check is ok, 1 on any warn or fail", flat)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("oss doctor` with no joined agents also exit 0", readme)
        self.assertIn("No agents joined is a doctor warning: exit 1", readme)
        self.assertIn("a positional name on `oss doctor` (pass `--agent`)", readme)


if __name__ == "__main__":
    unittest.main()
