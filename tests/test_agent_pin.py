"""SEC-AGENT-PIN: an agent's identity is pinned in daemon-owned state at `oss join`; a process that names another agent
(OSS_AGENT, --agent, a tool argument, a `from` field) without that agent's pin is refused for send, reply, peer ops and the
shim's inbox read/ack. Real socket, real ledger, temp OSS_HOME."""
import json, os, sqlite3, stat, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged as b, launch, paths  # noqa: E402
from oss.daemonclient import ask  # noqa: E402
from test_cli import Env  # noqa: E402


class Pins(Env):
    def setUp(self):
        super().setUp()
        for n in ("agent-a", "agent-b"):
            rc, out, err = self.join("claude", n, "--workspace", str(self.root / ("ws-" + n)))
            self.assertEqual(rc, 0, out + err)
        self.sock = str(self.root / "d.sock")
        self.pin = {n: (paths.agent_dir(n) / "pin").read_text().strip() for n in ("agent-a", "agent-b")}
        self.token = {n: (paths.agent_dir(n) / "token").read_text().strip() for n in ("agent-a", "agent-b")}
        self.addCleanup(os.environ.pop, "OSS_AGENT_PIN", None)

    def call(self, req):
        return ask(self.sock, req)

    def refused(self, out, *, hint=False):
        self.assertFalse(out.get("ok"), out)
        self.assertIn("identity check failed", out.get("error", ""), out)
        if hint:
            self.assertIn("oss join", out["error"])

    # ---- what is possible today (the repro) ----
    def test_repro_without_pins_any_local_process_can_act_as_another_agent(self):
        self.d.pins_required = False                       # the pre-change behaviour
        out = self.call({"op": "send", "from": "agent-b", "to": "some-bot", "message": "forged"})
        self.assertTrue(out.get("ok"), out)                # sent as agent-b by a caller holding nothing of agent-b's
        # the shim half: with OSS_AGENT=agent-b and no pin, the old code handed over agent-b's token file and inbox
        os.environ.pop("OSS_AGENT_PIN", None)
        pf = paths.agent_dir("agent-b") / "agent.json"
        legacy = json.loads(pf.read_text())
        legacy.pop("pinned")
        pf.write_text(json.dumps(legacy))
        env, _ = launch.resolve_env("agent-b")
        self.assertTrue(env["AB_BINDING_FILE"].endswith("agents/agent-b/token"))

    # ---- send, read, ack are refused across agents ----
    def test_send_as_another_agent_is_refused(self):
        for req in ({"from": "agent-b"}, {"from": "agent-b", "pin": self.pin["agent-a"]}, {"from": "agent-b", "pin": "x" * 43}):
            self.refused(self.call({"op": "send", "to": "some-bot", "message": "forged", **req}), hint=True)

    def test_the_legitimate_agent_is_still_accepted(self):
        out = self.call({"op": "send", "from": "agent-b", "to": "some-bot", "message": "hi", "pin": self.pin["agent-b"]})
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(self.call({"op": "whoami", "agent": "agent-a", "pin": self.pin["agent-a"]}), {"ok": True, "agent": "agent-a"})
        os.environ["OSS_AGENT_PIN"] = self.pin["agent-b"]
        env, _ = launch.resolve_env("agent-b")
        self.assertEqual((env["AB_AGENT"], env["AB_AGENT_PIN"]), ("agent-b", self.pin["agent-b"]))

    def test_read_and_ack_through_the_shim_need_the_agents_own_pin(self):
        """OSS_AGENT=agent-b with agent-a's pin (or none) must not get agent-b's inbox path or token file."""
        for pin in (self.pin["agent-a"], "", "y" * 43):
            os.environ["OSS_AGENT_PIN"] = pin
            if not pin:
                os.environ.pop("OSS_AGENT_PIN")
            with self.assertRaises(SystemExit) as cm:
                launch.resolve_env("agent-b")
            self.assertIn("oss", str(cm.exception))
        os.environ["OSS_AGENT_PIN"] = self.pin["agent-a"]
        with self.assertRaises(SystemExit) as cm:
            launch.resolve_env("agent-b")
        self.assertNotIn(self.pin["agent-a"], str(cm.exception))
        self.assertNotIn(self.token["agent-b"], str(cm.exception))

    def test_reply_ack_is_refused_across_agents(self):
        self.refused(self.call({"op": "reply", "id": "m1", "message": "x", "agent": "agent-b", "pin": self.pin["agent-a"]}))
        self.refused(self.call({"op": "reply", "id": "m1", "message": "x", "agent": "agent-b"}), hint=True)
        legit = self.call({"op": "reply", "id": "m1", "message": "x", "agent": "agent-b", "pin": self.pin["agent-b"]})
        self.assertNotIn("identity check failed", legit.get("error", ""))   # passes the gate; the id is simply unknown

    def test_peer_ops_check_the_token_owner_and_the_pin(self):
        tok_b = self.token["agent-b"]
        d = self.d
        d.names = {**d.names, "ag_b": "agent-b"} if "agent-b" not in d.names.values() else d.names
        with self.assertRaisesRegex(ValueError, "does not belong"):
            d.authorize({"op": "peer_send", "token": tok_b, "agent": "agent-a", "pin": self.pin["agent-a"]})
        with self.assertRaisesRegex(ValueError, "identity check failed"):
            d.authorize({"op": "peer_send", "token": tok_b, "pin": self.pin["agent-a"]})   # b's token, a's pin
        with self.assertRaisesRegex(ValueError, "identity check failed"):
            d.authorize({"op": "peer_status", "token": tok_b})
        self.assertEqual(d.authorize({"op": "peer_send", "token": tok_b, "pin": self.pin["agent-b"]}), "agent-b")

    # ---- pinned state ----
    def test_pinned_state_is_daemon_owned_0600_and_holds_only_a_hash(self):
        db = self.root / "l.db"
        for f in (db, paths.agent_dir("agent-a") / "pin", paths.agent_dir("agent-a") / "token"):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f)
        rows = dict(sqlite3.connect(str(db)).execute("SELECT name, pin_hash FROM agent_pins"))
        self.assertEqual(set(rows), {"agent-a", "agent-b"})
        self.assertNotIn(self.pin["agent-a"], rows["agent-a"])
        self.assertNotIn(self.pin["agent-a"].encode(), b"".join(p.read_bytes() for p in self.root.glob("l.db*")))
        self.assertNotEqual(self.pin["agent-a"], self.pin["agent-b"])

    def test_the_pin_reaches_only_its_own_harness_config(self):
        cfg = (self.root / "ws-agent-a")
        blob_a = "".join(p.read_text() for p in cfg.rglob("*") if p.is_file())
        self.assertNotIn(self.pin["agent-b"], blob_a)
        from oss.harness import Ctx
        self.assertEqual(Ctx("agent-a", "claude", "project", cfg).env()["OSS_AGENT_PIN"], self.pin["agent-a"])

    def test_rejoin_keeps_the_pin_and_leave_forgets_it(self):
        rc, out, err = self.join("claude", "agent-a", "--workspace", str(self.root / "ws-agent-a"))
        self.assertEqual(rc, 0, out + err)
        self.assertEqual((paths.agent_dir("agent-a") / "pin").read_text().strip(), self.pin["agent-a"])
        rc, out, err = self.run_cli("leave", "--agent", "agent-a")
        self.assertEqual(rc, 0, out + err)
        self.assertFalse(self.d.replies.db.execute("SELECT 1 FROM agent_pins WHERE name='agent-a'").fetchone())
        self.assertFalse((paths.agent_dir("agent-a")).exists())

    # ---- fail closed ----
    def test_missing_pin_file_fails_closed_with_a_rejoin_hint(self):
        (paths.agent_dir("agent-a") / "pin").unlink()
        os.environ.pop("OSS_AGENT_PIN", None)
        with self.assertRaises(SystemExit) as cm:
            launch.resolve_env("agent-a")
        self.assertIn("oss join --agent agent-a", str(cm.exception))

    def test_lost_daemon_state_fails_closed_with_a_rejoin_hint(self):
        self.d.replies.db.execute("DELETE FROM agent_pins WHERE name='agent-a'")
        out = self.call({"op": "whoami", "agent": "agent-a", "pin": self.pin["agent-a"]})
        self.refused(out, hint=True)
        os.environ["OSS_AGENT_PIN"] = self.pin["agent-a"]
        with self.assertRaises(SystemExit) as cm:
            launch.resolve_env("agent-a")
        self.assertIn("oss join", str(cm.exception))
        # and a re-join repairs it
        rc, out2, err = self.join("claude", "agent-a", "--workspace", str(self.root / "ws-agent-a"))
        self.assertEqual(rc, 0, out2 + err)
        new = (paths.agent_dir("agent-a") / "pin").read_text().strip()
        self.assertTrue(self.call({"op": "whoami", "agent": "agent-a", "pin": new}).get("ok"))

    def test_corrupt_pin_row_fails_closed_with_a_rejoin_hint(self):
        self.d.replies.db.execute("UPDATE agent_pins SET pin_hash='not-a-hash' WHERE name='agent-a'")
        out = self.call({"op": "send", "from": "agent-a", "to": "bot", "message": "x", "pin": self.pin["agent-a"]})
        self.refused(out, hint=True)
        self.assertIn("unreadable", out["error"])

    # ---- logs ----
    def test_refusals_are_audited_and_no_secret_reaches_the_log(self):
        self.call({"op": "send", "from": "agent-b", "to": "bot", "message": "x", "pin": self.pin["agent-a"]})
        self.call({"op": "whoami", "agent": "agent-b", "pin": self.pin["agent-a"]})
        self.call({"op": "send", "from": "agent-b", "to": "bot", "message": "ok", "pin": self.pin["agent-b"]})
        refused = [kw for e, kw in self.daemon_log if e == "agent-pin-refused"]
        self.assertGreaterEqual(len(refused), 2)
        self.assertEqual({r["reason"] for r in refused}, {"pin-mismatch"})
        blob = json.dumps(self.daemon_log)
        for secret in (*self.pin.values(), *self.token.values()):
            self.assertNotIn(secret, blob)

    # ---- compatibility ----
    def test_an_agent_with_no_pin_row_is_served_as_before(self):
        """Hand-wired agents and agents joined before pins keep working (logged once); `oss join` pins them."""
        out = self.call({"op": "send", "from": "hand-wired", "to": "bot", "message": "legacy"})
        self.assertTrue(out.get("ok"), out)
        self.assertIn("agent-unpinned", [e for e, _ in self.daemon_log])

    def test_daemon_config_can_turn_pins_off(self):
        self.d.pins_required = False
        self.assertTrue(self.call({"op": "send", "from": "agent-b", "to": "bot", "message": "x"}).get("ok"))


if __name__ == "__main__":
    unittest.main()
