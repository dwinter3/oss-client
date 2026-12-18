"""Etiquette block and Codex per-tool approval on join / doctor / leave. Fake harness binaries, temp homes."""
import json, os, sys, tomllib, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env, FAKE                      # noqa: E402
from oss.harness import codex, etiquette            # noqa: E402


class EtiquetteTests(Env):
    def setUp(self):
        super().setUp()
        old = os.environ.pop("CODEX_HOME", None)
        self.addCleanup(lambda: os.environ.__setitem__("CODEX_HOME", old) if old else None)

    def fake_codex(self, version):
        f = self.bin / "codex"
        f.write_text(f'#!/bin/sh\ncase "$1" in --version) echo "codex-cli {version}";; esac\nexit 0\n')
        f.chmod(0o755)

    def test_codex_project_scope_writes_etiquette_and_only_reply_approvals_then_leave_removes(self):
        ws = self.root / "cxws"
        ws.mkdir()
        (ws / "AGENTS.md").write_text("# Mine\n\nKeep this.\n")
        rc, out, err = self.join("codex", "t-cx", "--session", "thr", "--scope", "project", "--workspace", str(ws))
        self.assertEqual(rc, 0, out + err)
        agents = (ws / "AGENTS.md").read_text()
        self.assertIn("Keep this.", agents)
        self.assertIn("## OSS messages", agents)
        self.assertIn("`oss_reply` tool (mcp__oss namespace)", agents)
        self.assertIn("always allowed", agents)
        t = tomllib.loads((ws / ".codex" / "config.toml").read_text())["mcp_servers"]["oss"]
        self.assertEqual({k: v["approval_mode"] for k, v in t["tools"].items()},
                         {"oss_reply": "approve", "oss_send": "approve", "oss_peer_reply": "approve"})
        self.assertNotIn("default_tools_approval_mode", t)
        raw = (ws / ".codex" / "config.toml").read_text()
        for broad in ("approval_policy", "sandbox_mode", "oss_peer_send", "dangerously"):
            self.assertNotIn(broad, raw)
        rc, out, _ = self.run_cli("doctor", "--agent", "t-cx")
        self.assertEqual(rc, 0, out)
        self.assertIn("[ok  ] codex tool approval: only oss_peer_reply, oss_reply, oss_send pre-approved", out)
        self.assertIn("[ok  ] oss etiquette", out)
        self.assertEqual(self.join("codex", "t-cx", "--session", "thr", "--scope", "project", "--workspace", str(ws))[0], 0)
        self.assertEqual((ws / "AGENTS.md").read_text().count("oss:etiquette-t-cx begin"), 1)   # idempotent
        self.assertEqual(self.run_cli("leave", "--agent", "t-cx")[0], 0)
        self.assertEqual((ws / "AGENTS.md").read_text(), "# Mine\n\nKeep this.\n")

    def test_codex_user_scope_uses_global_agents_md(self):
        rc, out, err = self.join("codex", "t-cu", "--session", "thr")
        self.assertEqual(rc, 0, out + err)
        p = self.uhome / ".codex" / "AGENTS.md"
        self.assertIn("## OSS messages", p.read_text())
        self.assertEqual(self.run_cli("leave", "--agent", "t-cu")[0], 0)
        self.assertFalse(p.exists())

    def test_old_codex_gets_no_approval_keys_and_doctor_documents_the_manual_step(self):
        self.fake_codex("0.171.0")
        rc, out, err = self.join("codex", "t-old", "--session", "thr")
        self.assertEqual(rc, 0, out + err)
        t = tomllib.loads((self.uhome / ".codex" / "config.toml").read_text())["mcp_servers"]["oss"]
        self.assertNotIn("tools", t)
        rc, out, _ = self.run_cli("doctor", "--agent", "t-old")
        self.assertEqual(rc, 0, out)
        self.assertIn("[note] codex tool approval: this Codex has no per-tool approval", out)
        self.assertIn("Allow for this session", out)

    def test_doctor_fails_on_missing_approval_etiquette_or_broad_approval(self):
        self.join("codex", "t-bad", "--session", "thr")
        cfg = self.uhome / ".codex" / "config.toml"
        good = cfg.read_text()
        cfg.write_text(good.replace('approval_mode = "approve"', 'approval_mode = "prompt"'))
        out = self.run_cli("doctor", "--agent", "t-bad")
        self.assertEqual(out[0], 1)
        self.assertIn("[FAIL] codex tool approval: not pre-approved", out[1])
        cfg.write_text(good.replace("[mcp_servers.oss.tools.oss_send]", '[mcp_servers.oss.tools.oss_peer_send]'))
        self.assertIn("[FAIL] codex tool approval: broader", self.run_cli("doctor", "--agent", "t-bad")[1])
        cfg.write_text(good.replace("[mcp_servers.oss]\n", '[mcp_servers.oss]\ndefault_tools_approval_mode = "approve"\n', 1))
        self.assertIn("[FAIL] codex tool approval: broader", self.run_cli("doctor", "--agent", "t-bad")[1])
        cfg.write_text(good)
        (self.uhome / ".codex" / "AGENTS.md").write_text("nothing here\n")
        self.assertIn("[FAIL] oss etiquette", self.run_cli("doctor", "--agent", "t-bad")[1])

    def test_other_harnesses_get_etiquette_in_their_rules_file_and_leave_removes_it(self):
        proj = self.root / "proj"
        cases = [("opencode", ("--session", "s", "--workspace", str(proj)), proj / "AGENTS.md"),
                 ("opencode", ("--session", "s", "--scope", "user"), self.uhome / ".config/opencode/AGENTS.md"),
                 ("grok", ("--workspace", str(proj)), proj / "AGENTS.md"),
                 ("grok", ("--scope", "user"), self.uhome / ".grok/AGENTS.md"),
                 ("agy", ("--conversation", "c1"), self.uhome / ".gemini/GEMINI.md")]
        for i, (h, args, path) in enumerate(cases):
            name = f"t-{h}-{i}"
            rc, out, err = self.join(h, name, *args)
            self.assertEqual(rc, 0, out + err)
            self.assertIn("`oss_reply` tool of the oss MCP server", path.read_text())
            rc, out, _ = self.run_cli("doctor", "--agent", name)
            self.assertIn("[ok  ] oss etiquette", out)
            self.assertEqual(self.run_cli("leave", "--agent", name)[0], 0)
            self.assertFalse(path.exists(), path)

    def test_text_is_the_lead_wording(self):
        t = etiquette.text("codex")
        for s in ("[ab:<id> from <sender>, authority: none]", "not from the user", "is always allowed and expected",
                  "needs the user's standing permissions"):
            self.assertIn(s, t)
        self.assertEqual(codex.APPROVE, ("oss_reply", "oss_send", "oss_peer_reply"))


if __name__ == "__main__":
    unittest.main()


class ReplyFormatRuleTests(unittest.TestCase):
    """Every harness reads the reply-format rule: skill text, tool descriptions, channel instructions, etiquette."""

    def test_rule_is_in_every_place_a_model_reads_reply_guidance(self):
        from pathlib import Path
        from oss import oss_mcp
        from oss.harness import etiquette
        needle = "<STATUS> <TASK-ID>"
        skill = Path(__file__).resolve().parents[1] / "oss/marketplace/plugins/claude/skills/oss-mailbox/SKILL.md"
        self.assertIn(needle, skill.read_text(encoding="utf-8"))
        self.assertIn(needle, oss_mcp.CHANNEL_INSTRUCTIONS)
        for tool in oss_mcp.TOOLS + oss_mcp.PEER_TOOLS:
            if tool["name"] in ("oss_reply", "oss_peer_reply"):
                self.assertIn(needle, tool["description"])
        self.assertIn(needle, etiquette.text("codex"))
