"""GRM-83: `oss doctor --json` is one JSON object on stdout. `oss whoami` with nothing joined names the next join command."""
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import paths  # noqa: E402
from test_cli import Env  # noqa: E402

NONE = "No agents joined on this machine. Next: oss join --harness HARNESS --agent NAME"
DOCTOR_KEYS = {"version", "home", "agents", "checks", "ok"}
CHECK_KEYS = {"name", "status", "ok", "detail"}


class Grm83(Env):
    def one_json(self, out):
        data = json.loads(out)
        self.assertIsInstance(data, dict)
        self.assertEqual(out, json.dumps(data, indent=2) + "\n")
        return data

    def secrets(self, *names):
        found = [(self.root / "hubkey").read_text()]
        for name in names:
            tok = paths.agent_dir(name) / "token"
            if tok.is_file():
                found.append(tok.read_text().strip())
        return [s for s in found if s]

    def test_nothing_joined_is_json_for_doctor_and_the_join_line_for_whoami(self):
        rc_d, out_d, err_d = self.run_cli("doctor", "--json")
        self.assertEqual((rc_d, err_d), (1, ""))
        doctor = self.one_json(out_d)
        self.assertEqual(set(doctor), DOCTOR_KEYS)
        self.assertEqual(doctor["agents"], [])
        self.assertIs(doctor["ok"], False)
        for chk in doctor["checks"]:
            self.assertEqual(set(chk), CHECK_KEYS)
        self.assertIn("oss join --harness HARNESS --agent NAME",
                      next(c for c in doctor["checks"] if c["name"] == "joined agents")["detail"])

        rc_s, out_s, err_s = self.run_cli("status", "--json")
        self.assertEqual((rc_s, err_s), (0, ""))
        status = self.one_json(out_s)
        self.assertEqual(set(status), {"version", "daemon", "agents", "hint"})
        self.assertEqual(status["agents"], [])
        self.assertEqual((status["version"], doctor["version"]), (doctor["version"], status["version"]))

        rc_w, out_w, err_w = self.run_cli("whoami")
        self.assertEqual((rc_w, out_w.strip(), err_w), (0, NONE, ""))
        rc_j, out_j, err_j = self.run_cli("whoami", "--json")
        self.assertEqual((rc_j, err_j), (0, ""))
        who = self.one_json(out_j)
        self.assertEqual(set(who), {"version", "agents"})
        self.assertEqual(who["agents"], [])
        for secret in self.secrets():
            self.assertNotIn(secret, out_d + out_s + out_j)

    def test_daemon_down_and_hub_error_stay_one_object_and_omit_the_key(self):
        rc, out, err = self.join("opencode", "t-down", "--share-logs", "no", "--session", "s1",
                                 "--workspace", str(self.root / "pdown"))
        self.assertEqual(rc, 0, out + err)
        self.srv.close()
        os.unlink(self.root / "d.sock")
        rc_d, out_d, err_d = self.run_cli("doctor", "--json")
        self.assertEqual((rc_d, err_d), (1, ""))
        doctor = self.one_json(out_d)
        self.assertEqual(set(doctor), DOCTOR_KEYS)
        self.assertEqual(doctor["agents"], ["t-down"])
        self.assertIs(doctor["ok"], False)
        sock = next(c for c in doctor["checks"] if c["name"] == "daemon socket")
        self.assertEqual(sock["status"], "fail")
        self.assertIn("start the daemon", sock["detail"])
        rc_s, out_s, err_s = self.run_cli("status", "--json")
        self.assertEqual((rc_s, err_s), (0, ""))
        status = self.one_json(out_s)
        self.assertEqual(status["daemon"], {"running": False, "version": None})
        self.assertEqual(status["agents"][0]["state"], "offline")

        from oss import bridged
        key = (self.root / "hubkey").read_text()
        orig = bridged.Api.policy
        bridged.Api.policy = lambda _s: (_ for _ in ()).throw(OSError("boom " + key))
        self.addCleanup(lambda: setattr(bridged.Api, "policy", orig))
        rc_h, out_h, err_h = self.run_cli("doctor", "--json")
        self.assertEqual((rc_h, err_h), (1, ""))
        hub_doc = self.one_json(out_h)
        hub = next(c for c in hub_doc["checks"] if c["name"] == "hub reachable")
        self.assertEqual((hub["status"], hub["detail"]), ("fail", "not reachable (OSError)"))
        rc_t, out_t, err_t = self.run_cli("doctor")
        self.assertEqual(rc_t, 1)
        for secret in self.secrets("t-down"):
            self.assertNotIn(secret, out_d + out_s + out_h + out_t + err_t)
        self.assertNotIn("boom " + key, out_h + out_t)

    def test_commands_without_json_reject_the_flag(self):
        for cmd in ("leave", "who", "update", "devices", "uninstall", "help", "run"):
            with self.subTest(cmd=cmd):
                rc, out, err = self.run_cli(cmd, "--json")
                self.assertEqual(rc, 2, out + err)
                self.assertFalse(out.lstrip().startswith("{"), out)
                self.assertIn("--json", out + err)

    def test_help_says_doctor_json_and_the_whoami_line(self):
        rc_d, doctor, _ = self.run_cli("doctor", "--help")
        rc_w, who, _ = self.run_cli("whoami", "--help")
        self.assertEqual((rc_d, rc_w), (0, 0))
        doctor_flat, who_flat = (" ".join(x.split()) for x in (doctor, who))
        self.assertIn("--json prints {version, home, agents, checks: [{name, status, ok, detail}], ok}", doctor_flat)
        self.assertIn("no token is shown", who_flat)
        self.assertIn("one line names the next command (`oss join --harness HARNESS --agent NAME`)", who_flat)


if __name__ == "__main__":
    unittest.main()
