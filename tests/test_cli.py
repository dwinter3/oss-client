"""oss join / leave / doctor against an in-process daemon (real socket, real ledger, fake hub) and fake harness
binaries. Everything lives in a temp OSS_HOME and a temp user home: no real harness config is touched."""
import contextlib, gc, io, json, os, stat, sys, tempfile, time, unittest, warnings  # noqa: E401
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged as b, cli, files, launch, paths  # noqa: E402
from test_bridged import FakeAdapter  # noqa: E402
from test_reload import FakeApi  # noqa: E402

FAKE = {"claude": "2.1.351 (Claude Code)", "opencode": "2.5.1", "codex": "codex-cli 0.178.0",
        "grok": "grok 1.0.112", "agy": "agy 1.5.32", "kimi": "2.10.1"}


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # `oss run` chdirs into the agent workspace in-process (cli.py), which lives under self.tmp. Cleanups run LIFO, so
        # this one runs before tmp.cleanup: the process never sits in a deleted directory when the next test starts.
        self.addCleanup(os.chdir, os.getcwd())
        r = Path(self.tmp.name)
        self.root, self.uhome, self.ossh, self.bin = r, r / "uhome", r / "oss", r / "fakebin"
        for d in (self.uhome, self.ossh / "bin", self.bin):
            d.mkdir(parents=True)
        self.calls = r / "calls.log"
        for name, ver in FAKE.items():
            f = self.bin / name
            f.write_text(f'#!/bin/sh\necho "$0 $@ (cwd=$PWD)" >> "{self.calls}"\n'
                         f'case "$1" in --version) echo "{ver}";; esac\n'
                         f'[ "$1 $2 $3" = "plugin marketplace list" ] && echo "oss"\n'
                         f'[ "$1 $2" = "plugin list" ] && echo "oss@oss"\nexit 0\n')
            f.chmod(0o755)
        (self.ossh / "state.json").write_text('{"current": "0", "previous": []}')   # a managed install, so doctor's install checks are ok
        (self.ossh / "versions" / "0" / "venv" / "bin").mkdir(parents=True)
        (self.ossh / "versions" / "0" / "venv" / "bin" / "oss").write_text("#!/bin/sh\n")
        (self.ossh / "bin" / "oss").symlink_to(self.ossh / "versions" / "0" / "venv" / "bin" / "oss")
        (self.ossh / "bin" / "oss-shim").write_text("#!/bin/sh\n")
        (self.ossh / "bin" / "oss-shim").chmod(0o755)
        (self.ossh / "marketplace" / ".claude-plugin").mkdir(parents=True)
        (self.ossh / "marketplace" / ".claude-plugin" / "marketplace.json").write_text("{}")
        self.env = {"OSS_HOME": str(self.ossh), "PATH": f"{self.bin}:{self.ossh / 'bin'}:{os.environ['PATH']}"}
        old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        self.addCleanup(lambda: [os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v) for k, v in old.items()])
        self.cfg = r / "bridged.json"
        self.cfg.write_text(json.dumps({"agents": {"hand-wired": {"adapter": "claude", "inbox": str(r / "hw.jsonl")}},
                                        "socket": str(r / "d.sock"), "ledger": str(r / "l.db"),
                                        "api": "http://127.0.0.1:9", "hub_key_file": str(r / "hubkey")}))
        (r / "hubkey").write_text("not-a-real-key")
        self.api = FakeApi()
        specs, dropins = b.load_agents(self.cfg)
        names = {self.api.register(n): n for n in specs}
        self.ledger = b.Ledger(r / "l.db")
        self.addCleanup(self.ledger.close)   # the fixture's own connection: left open it surfaced as ResourceWarning in later tests
        self.d = b.Daemon(None, self.api, self.ledger, {a: FakeAdapter() for a in names}, "t", names=names)
        self.d.specs, self.d.dropins = dict(specs), set()
        self.addCleanup(self.d.replies.close)   # the Daemon's second (shared) ledger connection
        self.d.reload_source = lambda: b.load_agents(self.cfg)
        self.d.reload_lock = self.d.reload_lock
        # The fixture daemon logs from its own threads (including "socket-listener-dead" when the socket is closed at teardown).
        # Those lines go to a captured list, never to sys.stderr, where a late one would land inside another test's
        # redirect_stderr (the test_doctor_json flake). Cleanups run last-in first-out: close, wait for the listener, restore.
        self.daemon_log = []
        real_log = b.log
        b.log = lambda event, **kw: self.daemon_log.append((event, kw))
        self.addCleanup(lambda: setattr(b, "log", real_log))
        self.addCleanup(self._wait_for_listener_exit)
        self.srv = b.serve_socket(self.d, str(r / "d.sock"))
        self.addCleanup(self.srv.close)
        self._orig = b.build_adapter, b.Api.policy
        b.build_adapter = lambda spec: FakeAdapter()
        b.Api.policy = lambda self_: {}
        self.addCleanup(lambda: (setattr(b, "build_adapter", self._orig[0]), setattr(b.Api, "policy", self._orig[1])))

    def _wait_for_listener_exit(self, timeout=5.0):
        # TEST-FLAKE-02: wait for the accept loop itself, not for a log line. A loop still blocked in accept() when the next test opens
        # its socket can accept that test's connections (see _Listener in oss/bridged.py).
        self.srv.thread.join(timeout)
        self.assertFalse(self.srv.thread.is_alive(), "the daemon's accept loop did not stop after the listener was closed")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        # Unclosed sqlite connections (ledgers opened by earlier tests or by the CLI itself) are reported by the garbage
        # collector as ResourceWarning on stderr at an arbitrary later moment, which landed in whichever test happened to be
        # capturing (the other half of the test_doctor_json flake; unittest enables these warnings, production does not).
        # Collect before and after under an ignore filter so a stale one can never surface mid-test.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            gc.collect()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = cli.main(list(argv))
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
                    err.write(str(e.code) + "\n")
            gc.collect()
        return rc, out.getvalue(), err.getvalue()

    def join(self, harness, agent, *extra):
        return self.run_cli("join", "--harness", harness, "--agent", agent, "--daemon-config", str(self.cfg),
                            "--user-home", str(self.uhome), *extra)


class JoinLeaveTests(Env):
    def test_opencode_round_trip_is_reversible_and_idempotent(self):
        rc, out, err = self.join("opencode", "t-oc", "--session", "ses_abc", "--workspace", str(self.root / "proj"))
        self.assertEqual(rc, 0, out + err)
        oc = json.loads((self.root / "proj" / "opencode.json").read_text())
        ent = oc["mcp"]["servers"]["oss"]
        self.assertEqual(ent["command"], [str(self.ossh / "bin" / "oss-shim")])
        self.assertEqual(ent["environment"]["OSS_AGENT"], "t-oc")
        self.assertNotIn("token", json.dumps(oc))
        self.assertEqual(json.loads((self.root / "agents.d" / "t-oc.json").read_text()),
                         {"adapter": "opencode", "session": "ses_abc", "reply": "tool"})
        self.assertIn("t-oc", self.d.names.values())
        tok = paths.agent_dir("t-oc") / "token"
        self.assertEqual(stat.S_IMODE(tok.stat().st_mode), 0o600)
        self.assertEqual(self.ledger.binding_of("t-oc")["generation"], 1)
        # second join: no new generation, same files
        rc, out, err = self.join("opencode", "t-oc", "--session", "ses_abc", "--workspace", str(self.root / "proj"))
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(self.ledger.binding_of("t-oc")["generation"], 1)
        self.assertEqual(self.api.registered.count("t-oc"), 1)
        rc, out, _ = self.run_cli("doctor", "--agent", "t-oc")
        self.assertEqual(rc, 0, out)
        self.assertNotIn(tok.read_text(), out)
        rc, out, err = self.run_cli("leave", "--agent", "t-oc")
        self.assertEqual(rc, 0, out + err)
        self.assertFalse((self.root / "proj" / "opencode.json").exists())
        self.assertFalse((self.root / "agents.d" / "t-oc.json").exists())
        self.assertNotIn("t-oc", self.d.names.values())
        self.assertIsNone(self.ledger.binding_of("t-oc"))
        self.assertFalse(paths.agent_dir("t-oc").exists())
        self.assertIn("hand-wired", self.d.names.values())

    def test_existing_config_is_preserved_byte_for_key_and_restored_on_leave(self):
        p = self.uhome / ".config" / "opencode" / "opencode.json"
        p.parent.mkdir(parents=True)
        original = {"provider": {"amazon-bedrock": {"options": {"profile": "p"}}}, "mcp": {"servers": {"other": {"type": "local"}}}}
        p.write_text(json.dumps(original))
        rc, out, err = self.join("opencode", "t-oc2", "--session", "s", "--scope", "user")
        self.assertEqual(rc, 0, out + err)
        got = json.loads(p.read_text())
        self.assertEqual(got["provider"], original["provider"])
        self.assertIn("other", got["mcp"]["servers"])
        self.assertIn("oss", got["mcp"]["servers"])
        self.assertTrue(p.with_name("opencode.json.pre-oss").exists())
        self.assertEqual(self.run_cli("leave", "--agent", "t-oc2")[0], 0)
        self.assertEqual(json.loads(p.read_text()), original)

    def test_codex_and_grok_toml_blocks(self):
        for harness, rel in (("codex", ".codex/config.toml"), ("grok", ".grok/config.toml")):
            p = self.uhome / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('model = "x"\n\n[mcp_servers.other]\ncommand = "o"\n')
            before = p.read_text()
            args = ("--session", "thr1") if harness == "codex" else ("--scope", "user")
            rc, out, err = self.join(harness, f"t-{harness}", *args)
            self.assertEqual(rc, 0, out + err)
            import tomllib
            t = tomllib.loads(p.read_text())
            self.assertEqual(t["mcp_servers"]["oss"]["env"]["OSS_AGENT"], f"t-{harness}")
            self.assertEqual(t["mcp_servers"]["other"], {"command": "o"})
            self.assertEqual(self.run_cli("leave", "--agent", f"t-{harness}")[0], 0)
            self.assertEqual(p.read_text().strip(), before.strip())

    def test_toml_conflict_refused_and_rolled_back(self):
        p = self.uhome / ".codex" / "config.toml"
        p.parent.mkdir(parents=True)
        p.write_text('[mcp_servers.oss]\ncommand = "someone-else"\n')
        rc, out, err = self.join("codex", "t-cx", "--session", "t1")
        self.assertNotEqual(rc, 0)
        self.assertIn("already exists", err)
        self.assertEqual(p.read_text(), '[mcp_servers.oss]\ncommand = "someone-else"\n')
        self.assertFalse((self.root / "agents.d" / "t-cx.json").exists())   # rolled back, nothing half-wired
        self.assertNotIn("t-cx", self.d.names.values())

    def test_kimi_project_mcp_json(self):
        ws = self.root / "kws"
        p = ws / ".kimi-code" / "mcp.json"
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"mcpServers": {"other": {"command": "o"}}}))
        rc, out, err = self.join("kimi", "t-kimi", "--workspace", str(ws))
        self.assertEqual(rc, 0, out + err)
        got = json.loads(p.read_text())["mcpServers"]
        self.assertEqual((got["oss"]["env"]["OSS_AGENT"], got["oss"]["env"]["OSS_NO_PUMP"]), ("t-kimi", "1"))
        self.assertIs(got["oss"]["deferred"], False)
        self.assertEqual(got["other"], {"command": "o"})
        self.assertIn("oss_reply", (ws / "AGENTS.md").read_text())
        self.assertEqual(self.run_cli("leave", "--agent", "t-kimi")[0], 0)
        self.assertEqual(json.loads(p.read_text()), {"mcpServers": {"other": {"command": "o"}}})

    def test_agy_json(self):
        p = self.uhome / ".gemini" / "config" / "mcp_config.json"
        p.parent.mkdir(parents=True)
        p.write_text("")   # agy ships an empty file
        rc, out, err = self.join("agy", "t-agy", "--conversation", "conv-1")
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(json.loads(p.read_text())["mcpServers"]["oss"]["env"]["OSS_AGENT"], "t-agy")
        self.assertEqual(self.run_cli("leave", "--agent", "t-agy")[0], 0)

    def test_claude_installs_plugin_at_project_scope_and_allows_only_oss_tools(self):
        rc, out, err = self.join("claude", "t-cl", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 0, out + err)
        log = self.calls.read_text()
        self.assertIn("plugin install oss@oss --scope project", log)
        allow = json.loads((self.root / "ws" / ".claude" / "settings.local.json").read_text())["permissions"]["allow"]
        self.assertEqual(sorted(allow), sorted(f"mcp__plugin_oss_oss__{t}" for t in ("oss_reply", "oss_send", "oss_peer_send", "oss_peer_reply", "oss_inbox")))
        ad = json.loads((paths.agent_dir("t-cl") / "agent.json").read_text())
        self.assertTrue(ad["channel"])
        self.assertEqual(json.loads((self.root / "agents.d" / "t-cl.json").read_text())["adapter"], "claude")
        self.assertEqual(self.run_cli("leave", "--agent", "t-cl")[0], 0)
        self.assertIn("plugin uninstall oss@oss --scope project", self.calls.read_text())
        self.assertIn("plugin marketplace remove oss", self.calls.read_text())

    def test_refusals(self):
        self.assertNotEqual(self.join("opencode", "hand-wired", "--session", "s")[0], 0)   # wired by hand
        self.assertNotEqual(self.join("opencode", "Bad Name", "--session", "s")[0], 0)
        self.assertNotEqual(self.join("opencode", "t-nosess")[0], 0)                       # no --session
        (self.bin / "opencode").write_text('#!/bin/sh\necho 1.0.0\n')
        self.assertNotEqual(self.join("opencode", "t-old", "--session", "s")[0], 0)        # below the minimum
        self.assertFalse((self.root / "agents.d").exists() and any((self.root / "agents.d").iterdir()))

    def test_dry_run_writes_nothing(self):
        rc, out, _ = self.join("opencode", "t-dry", "--session", "s", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("would write", out)
        self.assertFalse(paths.agent_dir("t-dry").exists())

    def test_daemon_down_is_reported_not_restarted(self):
        self.srv.close()
        os.unlink(self.root / "d.sock")
        rc, _, err = self.join("opencode", "t-dd", "--session", "s")
        self.assertNotEqual(rc, 0)
        self.assertIn("not answering", err)

    def test_doctor_fails_on_loose_token_mode(self):
        self.join("opencode", "t-dm", "--session", "s")
        tok = paths.agent_dir("t-dm") / "token"
        os.chmod(tok, 0o644)
        rc, out, _ = self.run_cli("doctor", "--agent", "t-dm")
        self.assertEqual(rc, 1)
        self.assertIn("FAIL] token file", out)


class FilesTests(unittest.TestCase):
    def test_json_conflict_and_replace(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            m = []
            files.json_set(p, ["a", "b"], {"x": 1}, m)
            with self.assertRaises(files.Conflict):
                files.json_set(p, ["a", "b"], {"x": 2}, [])
            files.json_set(p, ["a", "b"], {"x": 2}, m, replace=True)
            files.remove_entries(m)
            self.assertFalse(p.exists())   # created by us, emptied, gone

    def test_invalid_json_refused(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            p.write_text("{oops")
            with self.assertRaises(ValueError):
                files.json_set(p, ["a"], 1, [])
            self.assertEqual(p.read_text(), "{oops")


class LaunchTests(Env):
    def test_shim_env_from_agent_file(self):
        self.join("claude", "t-sh", "--workspace", str(self.root / "ws2"))
        os.environ["OSS_AGENT_PIN"] = (paths.agent_dir("t-sh") / "pin").read_text().strip()   # what the harness config carries
        self.addCleanup(os.environ.pop, "OSS_AGENT_PIN", None)
        env, ad = launch.resolve_env("t-sh")
        self.assertEqual(env["AB_AGENT"], "t-sh")
        self.assertTrue(env["AB_BINDING_FILE"].endswith("agents/t-sh/token"))
        self.assertTrue(env["AB_CHANNEL_INBOX"].endswith("inbox.jsonl"))
        with self.assertRaises(SystemExit):
            launch.resolve_env("nobody")


if __name__ == "__main__":
    unittest.main()


class RunTests(Env):
    """`oss run claude` picks its channel flag from the host's managed allowlist. The tests pin that detection
    (claude.managed_allowlisted) so they never depend on this machine's Claude Code managed settings."""

    def run_print(self, allowlisted):
        self.join("claude", "t-run", "--workspace", str(self.root / "wsr"))
        with mock.patch("oss.harness.claude.managed_allowlisted", return_value=allowlisted):
            return self.run_cli("run", "claude", "--agent", "t-run", "--print", "--", "--model", "haiku")

    def test_run_print_passes_harness_flags_and_never_answers_the_dialog(self):
        rc, out, err = self.run_print(False)       # no managed allowlist: the dev-channel flag and its dialog
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.split(), ["claude", "--dangerously-load-development-channels", "plugin:oss@oss", "--model", "haiku"])
        self.assertIn("confirm yourself", err)

    def test_run_print_with_a_managed_allowlist_uses_channels_and_shows_no_dialog_warning(self):
        rc, out, err = self.run_print(True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.split(), ["claude", "--channels", "plugin:oss@oss", "--model", "haiku"])
        self.assertNotIn("--dangerously-load-development-channels", out)
        self.assertNotIn("confirm yourself", err)

    def test_managed_allowlist_detection_reads_only_the_managed_settings_files(self):
        from oss.harness import claude
        ok = {"channelsEnabled": True, "allowedChannelPlugins": [{"plugin": claude.PLUGIN, "marketplace": claude.MARKETPLACE}]}
        cases = [({"/etc/claude-code/managed-settings.json": ok}, True),
                 ({"/Library/Application Support/ClaudeCode/managed-settings.json": ok}, True),
                 ({}, False),
                 ({"/etc/claude-code/managed-settings.json": {**ok, "channelsEnabled": False}}, False),
                 ({"/etc/claude-code/managed-settings.json": {"channelsEnabled": True, "allowedChannelPlugins": [
                     {"plugin": "other", "marketplace": claude.MARKETPLACE}]}}, False)]
        for files_, want in cases:
            with self.subTest(files=sorted(files_), want=want), \
                    mock.patch("oss.harness.claude.paths.read_json", side_effect=lambda p, d=None, f=files_: f.get(str(p), d)):
                self.assertIs(claude.managed_allowlisted(), want)


class RollbackTests(Env):
    def test_failed_rejoin_keeps_the_working_agent(self):
        proj = str(self.root / "projx")
        self.assertEqual(self.join("opencode", "t-keep", "--session", "ses_one", "--workspace", proj)[0], 0)
        cfgp = Path(proj) / "opencode.json"
        d = json.loads(cfgp.read_text())
        d["mcp"]["servers"]["oss"]["environment"]["OSS_AGENT"] = "someone-else"   # now a different entry owns the key
        cfgp.write_text(json.dumps(d))
        rc, _, err = self.join("opencode", "t-keep", "--session", "ses_two", "--workspace", proj)
        self.assertNotEqual(rc, 0)
        self.assertIn("rolling back", err)
        self.assertEqual(json.loads((self.root / "agents.d" / "t-keep.json").read_text())["session"], "ses_one")
        self.assertEqual(self.ledger.binding_of("t-keep")["generation"], 1)
        self.assertTrue((paths.agent_dir("t-keep") / "agent.json").is_file())
        self.assertEqual(json.loads(cfgp.read_text())["mcp"]["servers"]["oss"]["environment"]["OSS_AGENT"], "someone-else")
        self.assertIn("t-keep", self.d.names.values())
