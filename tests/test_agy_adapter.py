"""Offline tests for the agy global-MCP generator/merger. Every path, including HOME, is temporary."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
import oss_mcp  # noqa: E402

SERVER = Path(__file__).resolve().parents[1] / "oss" / "oss_mcp.py"


class AgyAdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.home.mkdir(mode=0o700)
        self.bind = self.home / ".grok-bridge" / "bind" / "agy-test.token"
        self.bind.parent.mkdir(parents=True)
        self.bind.write_text("secret-binding-token-that-must-not-be-printed")
        self.bind.chmod(0o600)
        self.config = self.home / ".gemini" / "antigravity" / "mcp_config.json"
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)
        for key in ("AB_SOCKET", "AB_CHANNEL_INBOX"):
            self.env.pop(key, None)
        self.env["AB_AGENT"] = "wrong-agent-from-environment"
        self.env["AB_BINDING_FILE"] = "/wrong/binding/from/environment"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SERVER), *map(str, args)],
            capture_output=True, text=True, timeout=30, env=self.env, cwd=self.home,
        )

    def config_args(self, *extra):
        return (
            "--agent", "agy-test",
            "--binding-file", str(self.bind),
            "--python", sys.executable,
            "--script", str(SERVER),
            *extra,
        )

    def generated(self, *extra):
        result = self.run_cli("--agy-config", *self.config_args(*extra))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), result

    def write_config(self, value, raw=False, mode=0o600):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.write_text(value if raw else json.dumps(value, indent=2) + "\n")
        self.config.chmod(mode)

    def snapshot(self):
        return {
            str(path.relative_to(self.home)): path.read_bytes()
            for path in self.home.rglob("*") if path.is_file()
        }

    def test_generator_emits_exact_entry_and_writes_nothing(self):
        before = self.snapshot()
        snippet, result = self.generated()
        self.assertEqual(snippet, {"mcpServers": {"oss": {
            "command": sys.executable,
            "args": ["-I", str(SERVER)],
            "env": {
                "AB_AGENT": "agy-test",
                "AB_BINDING_FILE": str(self.bind),
            },
        }}})
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn("secret-binding-token", result.stdout + result.stderr)
        self.assertFalse(self.config.exists())

    def test_generator_supports_named_server_and_socket(self):
        snippet, _ = self.generated("--server-name", "oss-agy", "--socket", str(self.home / "bridge.sock"))
        entry = snippet["mcpServers"]["oss-agy"]
        self.assertEqual(entry["env"]["AB_SOCKET"], str(self.home / "bridge.sock"))
        self.assertEqual(entry["env"]["AB_AGENT"], "agy-test")
        self.assertNotIn("oss", snippet["mcpServers"])

    def test_generator_can_take_identity_from_environment(self):
        self.env["AB_AGENT"] = "agy-from-env"
        self.env["AB_BINDING_FILE"] = str(self.bind)
        result = self.run_cli("--agy-config", "--python", sys.executable, "--script", SERVER)
        self.assertEqual(result.returncode, 0, result.stderr)
        env = json.loads(result.stdout)["mcpServers"]["oss"]["env"]
        self.assertEqual(env, {"AB_AGENT": "agy-from-env", "AB_BINDING_FILE": str(self.bind)})

    def test_preview_does_not_write_and_apply_preserves_unrelated_entries(self):
        original = {
            "theme": "dark",
            "mcpServers": {
                "other": {"command": "/bin/other", "args": ["--keep"], "env": {"KEEP": "yes"}},
            },
        }
        self.write_config(original, mode=0o640)
        before = self.config.read_bytes()

        preview = self.run_cli("--merge-agy-config", self.config, *self.config_args())
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(self.config.read_bytes(), before)
        self.assertIn("--- ", preview.stdout)
        self.assertIn("+++ ", preview.stdout)
        self.assertIn('+    "oss": {', preview.stdout)
        self.assertIn("preview only", preview.stderr)
        self.assertIn("secret-binding-token", self.bind.read_text())
        self.assertNotIn("secret-binding-token", preview.stdout + preview.stderr)

        applied = self.run_cli("--merge-agy-config", self.config, *self.config_args(), "--apply")
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn('+    "oss": {', applied.stdout)
        merged = json.loads(self.config.read_text())
        self.assertEqual(merged["theme"], "dark")
        self.assertEqual(merged["mcpServers"]["other"], original["mcpServers"]["other"])
        self.assertEqual(merged["mcpServers"]["oss"], self.generated()[0]["mcpServers"]["oss"])
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        self.assertEqual(sorted(p.name for p in self.config.parent.iterdir()), ["mcp_config.json"])

        # A second apply is a true no-op, not a rewrite.
        before_again = self.config.read_bytes()
        again = self.run_cli("--merge-agy-config", self.config, *self.config_args(), "--apply")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(again.stdout, "")
        self.assertIn("already up to date", again.stderr)
        self.assertEqual(self.config.read_bytes(), before_again)

    def test_conflicting_server_is_refused_and_only_named_entry_can_be_replaced(self):
        original = {
            "keepTopLevel": {"nested": [1, 2, 3]},
            "mcpServers": {
                "oss": {"command": "/do/not/overwrite", "args": []},
                "other": {"command": "/also/keep"},
            },
        }
        self.write_config(original)
        before = self.config.read_bytes()

        refused = self.run_cli("--merge-agy-config", self.config, *self.config_args(), "--apply")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("refusing to overwrite", refused.stderr)
        self.assertEqual(self.config.read_bytes(), before)

        replaced = self.run_cli(
            "--merge-agy-config", self.config, *self.config_args(), "--replace-server", "--apply"
        )
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        merged = json.loads(self.config.read_text())
        self.assertEqual(merged["keepTopLevel"], original["keepTopLevel"])
        self.assertEqual(merged["mcpServers"]["other"], original["mcpServers"]["other"])
        self.assertEqual(merged["mcpServers"]["oss"], self.generated()[0]["mcpServers"]["oss"])

    def test_malformed_existing_config_is_never_touched(self):
        cases = (
            '{"mcpServers":',
            '[]',
            '{"mcpServers": []}',
        )
        for raw in cases:
            with self.subTest(raw=raw):
                self.write_config(raw, raw=True)
                before = self.config.read_bytes()
                result = self.run_cli("--merge-agy-config", self.config, *self.config_args(), "--apply")
                self.assertEqual(result.returncode, 1)
                self.assertTrue(result.stderr.startswith("oss_mcp.py:"))
                self.assertEqual(self.config.read_bytes(), before)

    def test_pure_merge_helper_preserves_input_and_refuses_conflicts(self):
        existing = {"mcpServers": {"other": {"command": "x"}}, "x": 1}
        entry = self.generated()[0]["mcpServers"]["oss"]
        merged, changed = oss_mcp.merge_agy_server(existing, "oss", entry)
        self.assertTrue(changed)
        self.assertEqual(existing, {"mcpServers": {"other": {"command": "x"}}, "x": 1})
        self.assertEqual(merged["mcpServers"]["other"], {"command": "x"})
        self.assertEqual(merged["x"], 1)
        with self.assertRaisesRegex(oss_mcp.ConfigConflict, "refusing to overwrite"):
            oss_mcp.merge_agy_server(existing, "other", entry)


if __name__ == "__main__":
    unittest.main()