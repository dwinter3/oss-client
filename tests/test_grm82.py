"""GRM-82: `oss status` is the short list (including when nothing is joined or the daemon is down). `oss doctor` stays the checklist."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402

NONE = "No agents joined on this machine. Next: oss join --harness HARNESS --agent NAME"
DAEMON_DOWN = "The OSS daemon is not running. Start it, then run `oss doctor`."
HINT = "No agents joined on this machine. Run `oss join --harness <harness> --agent <name>` to add one."


class Grm82(Env):
    def test_nothing_joined_is_one_line_and_doctor_stays_the_checklist(self):
        rc, out, err = self.run_cli("status")
        self.assertEqual((rc, out.strip(), err), (0, NONE, ""))
        rc_c, out_c, err_c = self.run_cli("status", "--compact")
        self.assertEqual((rc_c, out_c.strip(), err_c), (0, NONE, ""))
        rc_j, out_j, err_j = self.run_cli("status", "--json")
        self.assertEqual((rc_j, err_j), (0, ""))
        data = json.loads(out_j)
        self.assertEqual(set(data), {"version", "daemon", "agents", "hint"})
        self.assertEqual(data["agents"], [])
        self.assertEqual(data["daemon"], {"running": False, "version": None})
        self.assertEqual(data["hint"], HINT)
        rc_d, out_d, err_d = self.run_cli("doctor")
        self.assertEqual((rc_d, err_d), (1, ""))
        self.assertIn("agents=none", out_d)
        self.assertIn("[ok  ]", out_d)
        self.assertIn("joined agents:", out_d)
        self.assertNotIn(NONE, out_d)

    def test_daemon_down_names_the_fix_and_still_lists_the_agent(self):
        rc, out, err = self.join("opencode", "t-down", "--share-logs", "no", "--session", "s1",
                                 "--workspace", str(self.root / "pdown"))
        self.assertEqual(rc, 0, out + err)
        self.srv.close()
        os.unlink(self.root / "d.sock")
        rc, out, err = self.run_cli("status")
        self.assertEqual(rc, 0, err)
        lines = out.strip().splitlines()
        self.assertEqual(lines[0], DAEMON_DOWN)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith("t-down\topencode\t"))
        rc_j, out_j, _ = self.run_cli("status", "--json")
        data = json.loads(out_j)
        self.assertEqual(rc_j, 0)
        self.assertEqual(set(data), {"version", "daemon", "agents"})
        self.assertEqual(data["daemon"], {"running": False, "version": None})
        self.assertEqual(data["agents"][0]["state"], "offline")
        rc_c, out_c, _ = self.run_cli("status", "--compact")
        self.assertEqual(out_c.strip(), "t-down\topencode\toffline\t-")

    def test_daemon_up_is_only_the_agent_line(self):
        rc, out, err = self.join("opencode", "t-up", "--share-logs", "no", "--session", "s1",
                                 "--workspace", str(self.root / "pup"))
        self.assertEqual(rc, 0, out + err)
        rc, out, err = self.run_cli("status")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(out.strip().splitlines()), 1)
        self.assertTrue(out.startswith("t-up\topencode\t"))
        self.assertNotIn("OSS daemon", out)
        self.assertNotIn("No agents joined", out)

    def test_help_says_which_command_is_which(self):
        rc_s, status, _ = self.run_cli("status", "--help")
        rc_d, doctor, _ = self.run_cli("doctor", "--help")
        rc_t, top, _ = self.run_cli("--help")
        self.assertEqual((rc_s, rc_d, rc_t), (0, 0, 0))
        status_flat, doctor_flat, top_flat = (" ".join(x.split()) for x in (status, doctor, top))
        self.assertIn("not the diagnostic checklist (`oss doctor` is that)", status_flat)
        self.assertIn("the daemon down, one line says to start it", status_flat)
        self.assertIn("`oss status` is the short list of agents joined on this machine", doctor_flat)
        self.assertIn("not the short agent list (`oss status`)", top_flat)
        self.assertIn("status [--json | --compact]", top_flat)
        self.assertIn("short list of agents joined on this machine, not the diagnostic checklist", top_flat)
