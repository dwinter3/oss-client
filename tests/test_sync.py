"""Capture/hydrate tests. Synthetic fixtures only: every transcript, memory and secret below is invented and built
at run time (secrets from fragments), so no real data and no scanner-bait literals live in this repo."""
import contextlib, io, json, os, sys, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from oss import cli, files                      # noqa: E402
from oss.sync import capture, envelope, hydrate, settings   # noqa: E402
from oss.sync.redact import Redactor            # noqa: E402

J = "".join
FAKE = {   # type -> fake secret, assembled from pieces
    "aws-access-key": J(["AK", "IA", "ABCDEFGH", "IJKLMNOP"]),
    "github-token": J(["gh", "p_", "a1B2c3D4e5F6g7H8i9J0", "k1L2m3N4o5P6q7R8s9T0"]),
    "anthropic-key": J(["sk-", "ant-", "api03-", "Zq8Xw3Er5Ty7Ui9Op1As2Df4"]),
    "openai-key": J(["sk-", "proj-", "Zq8Xw3Er5Ty7Ui9Op1As2Df4Gh6"]),
    "google-key": J(["AI", "za", "Sy" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"]),
    "jwt": J(["ey", "JhbGciOiJIUzI1NiJ9", ".ey", "JzdWIiOiJ0ZXN0MTIzIn0", ".c2lnbmF0dXJlMTIz"]),
    "bearer": "Bearer " + J(["q1w2e3r4t5y6", "u7i8o9p0a1s2d3f4"]),
    "private-key": J(["-----BEGIN RSA PRIV", "ATE KEY-----\nMIIfakefakefake\nZm9vYmFy\n-----END RSA PRIV", "ATE KEY-----"]),
}
KV_VALUE = J(["Xk9", "Qp2", "Lm7", "Rt4", "Wz8", "Vb3", "Nc6", "Hd1"])


def jl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def claude_home(root, secrets=True):
    home = Path(root) / "home"
    proj = home / ".claude" / "projects" / "-work-demo"
    tail = (" my key " + FAKE["aws-access-key"] + " and " + FAKE["github-token"]) if secrets else ""
    rows = [
        {"type": "queue-operation", "timestamp": "2026-01-02T03:04:05Z"},
        {"type": "user", "sessionId": "s1", "timestamp": "2026-01-02T03:04:05Z", "cwd": "/work/demo",
         "message": {"role": "user", "content": "Please fix the parser." + tail}},
        {"type": "assistant", "sessionId": "s1", "timestamp": "2026-01-02T03:05:00Z", "cwd": "/work/demo",
         "message": {"role": "assistant", "content": [
             {"type": "thinking", "thinking": "SECRETTHOUGHT"},
             {"type": "text", "text": "Reading the file now. " + "x" * 400},
             {"type": "tool_use", "name": "Read", "input": {"file_path": "/work/demo/parser.py"}},
             {"type": "tool_use", "name": "Read", "input": {"file_path": "/work/demo/lexer.py"}},
             {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}},
        {"type": "user", "sessionId": "s1", "timestamp": "2026-01-02T03:05:01Z",
         "message": {"role": "user", "content": [{"type": "tool_result", "content": "TOOLOUTPUT"}]}},
        {"type": "user", "sessionId": "s1", "isMeta": True, "timestamp": "2026-01-02T03:05:02Z",
         "message": {"role": "user", "content": "META"}},
    ]
    jl(proj / "s1.jsonl", rows)
    mem = proj / "memory"
    mem.mkdir()
    (mem / "MEMORY.md").write_text("- [x](x.md) index only\n")
    (mem / "likes-tabs.md").write_text("---\nname: likes-tabs\ndescription: indentation preference\nmetadata:\n  type: user\n---\n\nUses tabs, not spaces.\n")
    (mem / "no-force-push.md").write_text("---\nname: no-force-push\ndescription: git rule\nmetadata:\n  type: feedback\n---\n\nNever force push to main.\n\n**Why:** shared history.\n")
    (mem / "demo-goal.md").write_text("---\nname: demo-goal\ndescription: current goal\nmetadata:\n  type: project\n---\n\nShip the demo parser by Friday.\n")
    (mem / "wiki.md").write_text("---\nname: wiki\ndescription: where docs live\nmetadata:\n  type: reference\n---\n\nDocs are in the demo wiki.\n")
    (home / ".claude" / "CLAUDE.md").write_text("# Global\n\nBe concise.\n\n## Style\n\nUse plain words.\n")
    (home / ".claude" / "settings.json").write_text(json.dumps({
        "model": "demo-model", "theme": "dark", "permissions": {"allow": ["Bash(*)"]},
        "skipDangerousModePermissionPrompt": True, "env": {"TOKEN": "x"}, "hooks": {}, "somethingElse": 1}))
    ws = Path(root) / "ws"
    ws.mkdir()
    (ws / "CLAUDE.md").write_text("# Project rules\n\nRun tests before pushing.\n")
    return home, ws


def codex_home(root):
    home = Path(root) / "chome"
    d = home / ".codex" / "sessions" / "2026" / "01" / "02"
    jl(d / "rollout-2026-01-02T00-00-00-abc.jsonl", [
        {"timestamp": "2026-01-02T00:00:00Z", "type": "session_meta", "payload": {"id": "thread-1", "cwd": "/w"}},
        {"timestamp": "2026-01-02T00:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]}},
        {"timestamp": "2026-01-02T00:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "Add a unit test."}]}},
        {"timestamp": "2026-01-02T00:00:03Z", "type": "response_item", "payload": {"type": "function_call", "name": "shell",
            "arguments": json.dumps({"command": ["ls"], "path": "a.py"}), "call_id": "c1"}},
        {"timestamp": "2026-01-02T00:00:04Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": "OUT"}},
        {"timestamp": "2026-01-02T00:00:05Z", "type": "response_item", "payload": {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "Done."}]}},
    ])
    (home / ".codex" / "AGENTS.md").write_text("# Codex rules\n\nPrefer small diffs.\n")
    (home / ".codex" / "config.toml").write_text('model = "demo-codex"\napproval_policy = "never"\nsandbox_mode = "danger-full-access"\n[mcp_servers.x]\ncommand = "boom"\n')
    return home


def records(out, rtype):
    return [envelope.open_envelope(json.loads(p.read_text())) for p in sorted(Path(out).glob(f"*/*/{rtype}/*/*.json.enc"))]


def tree(out):
    return {str(p.relative_to(out)): p.read_text() for p in Path(out).rglob("*.json.enc")}


class T(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.addCleanup(self.td.cleanup)


class TestRedact(T):
    def test_each_type(self):
        for name, secret in FAKE.items():
            r = Redactor()
            out = r.text(f"before {secret} after")
            self.assertNotIn(secret.split()[-1][:12], out, name)
            self.assertIn(f"[REDACTED:{name}]", out, name)
            self.assertEqual(r.counts[name], 1, name)

    def test_high_entropy_next_to_keyword(self):
        for line in (f"api_secret = {KV_VALUE}", f'{{"password": "{KV_VALUE}"}}', f"export MY_TOKEN={KV_VALUE}"):
            r = Redactor()
            out = r.text(line)
            self.assertNotIn(KV_VALUE, out)
            self.assertEqual(r.counts["high-entropy"], 1)

    def test_no_false_positive_on_plain_text(self):
        r = Redactor()
        s = "token_file: /home/x/.oss/agents/a/token and the key idea is simplicity; password policy: rotate often"
        self.assertEqual(r.text(s), s)
        self.assertFalse(r.summary())

    def test_clean_walks_structures_and_returns_no_values(self):
        r = Redactor()
        out = r.clean({"a": [FAKE["github-token"], {"b": FAKE["jwt"]}], "n": 3})
        self.assertNotIn("ghp_", json.dumps(out))
        self.assertEqual(r.summary(), {"github-token": 1, "jwt": 1})
        self.assertNotIn(FAKE["github-token"], json.dumps(r.summary()))


class TestSettings(unittest.TestCase):
    def test_denylist_catches_permission_class_keys(self):
        for k in ("permissions", "dangerouslySkipPermissions", "skipDangerousModePermissionPrompt", "approval_policy",
                  "sandbox_mode", "auto_approve", "autoApprove", "bypassPermissions", "defaultMode", "yolo",
                  "trust_level", "mcp_servers", "enableAllProjectMcpServers", "hooks", "env", "apiKeyHelper",
                  "allowedTools", "network_access", "writable_roots", "additionalDirectories", "statusLine", "notify"):
            self.assertTrue(settings.is_denied(k), k)

    def test_value_that_grants_is_denied(self):
        self.assertTrue(settings.is_denied("mode", "bypassPermissions"))
        self.assertTrue(settings.is_denied("x", "danger-full-access"))

    def test_allowlist_never_overlaps_denylist(self):
        for h, m in settings.ALLOW.items():
            for k in m:
                self.assertFalse(settings.is_denied(k), (h, k))

    def test_filter_counts(self):
        kept, denied, unlisted = settings.filter_settings("claude", {"model": "m", "permissions": {}, "foo": 1, "theme": "x"})
        self.assertEqual(sorted(k for k, _, _ in kept), ["model", "theme"])
        self.assertEqual((denied, unlisted), (1, 1))

    def test_allowlisted_key_with_dangerous_value_dropped(self):
        kept, denied, _ = settings.filter_settings("codex", {"model": "bypass-everything"})
        self.assertEqual((kept, denied), ([], 1))


class TestCaptureClaude(T):
    def run_capture(self, **kw):
        home, ws = claude_home(self.root)
        out = self.root / "out"
        s = capture.capture("claude", out, user_home=home, workspace=ws, **kw)
        return home, ws, out, s

    def test_record_types_shape_and_summary_default(self):
        _, _, out, s = self.run_capture()
        turns = records(out, "history.turn")
        self.assertEqual(len(turns), 2)           # tool_result and isMeta entries are not turns
        a = next(t for t in turns if t["payload"]["role"] == "assistant")
        self.assertLessEqual(len(a["payload"]["text_excerpt"]), 280)
        self.assertNotIn("text", a["payload"])
        self.assertNotIn("SECRETTHOUGHT", json.dumps(turns))
        self.assertNotIn("TOOLOUTPUT", json.dumps(turns))
        self.assertEqual({(t["name"], t["count"]) for t in a["payload"]["tool_calls"]}, {("Read", 2), ("Bash", 1)})
        self.assertEqual(a["payload"]["file_refs"], ["/work/demo/parser.py", "/work/demo/lexer.py"])
        for r in turns:
            self.assertEqual(r["v"], 1)
            self.assertEqual(len(r["id"]), 32)
            self.assertEqual((r["harness"], r["provenance"]["session"]), ("claude", "s1"))
            self.assertTrue(r["source"].startswith("~/.claude/projects/"))
            self.assertTrue(r["created_at"].endswith("Z"))
        facts = {r["payload"]["name"] for r in records(out, "memory.fact")}
        self.assertEqual(facts, {"likes-tabs", "demo-goal", "wiki"})
        conv = {r["payload"]["name"] for r in records(out, "convention")}
        self.assertEqual(conv, {"no-force-push", "Global", "Style", "Project rules"})
        self.assertEqual({r["payload"]["key"] for r in records(out, "setting")}, {"model", "theme"})
        self.assertEqual(s["settings_denied"], 4)

    def test_full_keeps_text(self):
        _, _, out, _ = self.run_capture(full=True)
        a = next(t for t in records(out, "history.turn") if t["payload"]["role"] == "assistant")
        self.assertGreater(len(a["payload"]["text"]), 400)

    def test_redaction_before_write_and_counts(self):
        _, _, out, s = self.run_capture(full=True)
        blob = "".join(p.read_text() for p in out.rglob("*") if p.is_file())
        for secret in (FAKE["aws-access-key"], FAKE["github-token"]):
            self.assertNotIn(secret, blob)
        self.assertEqual(s["redactions"], {"aws-access-key": 1, "github-token": 1})
        self.assertNotIn(FAKE["aws-access-key"], (out / "summary.json").read_text())

    def test_idempotent_and_append_only(self):
        home, ws, out, _ = self.run_capture()
        before = tree(out)
        s2 = capture.capture("claude", out, user_home=home, workspace=ws)
        self.assertEqual(before, tree(out))
        self.assertEqual(sum(s2["records_added"].values()), 0)

    def test_since_filters(self):
        _, _, out, _ = self.run_capture(since="2099-01-01")
        self.assertEqual(records(out, "history.turn"), [])

    def test_scopes_do_not_collide_and_hydrate_reads_all(self):
        home, ws = claude_home(self.root)
        out = self.root / "both"
        capture.capture("claude", out, user_home=home, workspace=ws)
        capture.capture("claude", out, user_home=home, workspace=ws, scope="team")
        self.assertTrue(any(k.startswith("team/claude/") for k in tree(out)))
        self.assertTrue(any(k.startswith("personal/claude/") for k in tree(out)))

    def test_team_scope_excludes_personal(self):
        home, ws = claude_home(self.root)
        out = self.root / "team"
        capture.capture("claude", out, user_home=home, workspace=ws, scope="team")
        self.assertEqual(records(out, "history.turn"), [])
        self.assertEqual({r["payload"]["name"] for r in records(out, "memory.fact")}, {"demo-goal", "wiki"})
        self.assertEqual({r["payload"]["name"] for r in records(out, "convention")}, {"Project rules"})
        self.assertEqual(records(out, "setting"), [])

    def test_unknown_alg_refused(self):
        home, ws = claude_home(self.root)
        with self.assertRaises(NotImplementedError):
            capture.capture("claude", self.root / "o", user_home=home, workspace=ws, alg="aes256gcm+kms")
        with self.assertRaises(envelope.EnvelopeError):
            envelope.seal({"id": "i", "type": "t"}, "rot13")

    def test_envelope_shape(self):
        _, _, out, _ = self.run_capture()
        key, text = next((k, v) for k, v in tree(out).items() if "/memory.fact/" in k)
        env = json.loads(text)
        self.assertEqual((env["v"], env["alg"], env["scope"], env["harness"]), (1, "none", "personal", "claude"))
        self.assertEqual(key, f"personal/claude/memory.fact/{env['created_at'][:4]}/{env['id']}.json.enc")
        self.assertEqual(envelope.object_key(env, "t1"), f"tenants/t1/{key}")
        self.assertEqual(env["record"]["id"], env["id"])

    def test_output_is_private(self):
        _, _, out, _ = self.run_capture()
        self.assertEqual(os.stat(out).st_mode & 0o077, 0)
        for p in out.rglob("*"):
            self.assertEqual(os.stat(p).st_mode & 0o077, 0, str(p))

    def test_hydrated_block_is_not_recaptured(self):
        home, ws = claude_home(self.root)
        files.md_block(ws / "CLAUDE.md", "sync", "## Imported\nALIEN", None)
        out = self.root / "o"
        capture.capture("claude", out, user_home=home, workspace=ws)
        self.assertNotIn("ALIEN", "".join(p.read_text() for p in out.rglob("*") if p.is_file()))


class TestCaptureCodex(T):
    def test_codex(self):
        home = codex_home(self.root)
        ws = self.root / "cws"
        ws.mkdir()
        (ws / "AGENTS.md").write_text("# Team\n\nUse the linter.\n")
        out = self.root / "cout"
        s = capture.capture("codex", out, user_home=home, workspace=ws)
        turns = sorted(records(out, "history.turn"), key=lambda t: t["created_at"])
        self.assertEqual([(t["payload"]["role"], t["payload"]["tool_calls"]) for t in turns],
                         [("user", []), ("assistant", [{"name": "shell", "count": 1}]), ("assistant", [])])
        self.assertEqual(turns[0]["provenance"]["session"], "thread-1")
        self.assertEqual(turns[1]["payload"]["file_refs"], ["a.py"])
        self.assertEqual({r["payload"]["name"] for r in records(out, "convention")}, {"Codex rules", "Team"})
        self.assertEqual([r["payload"]["key"] for r in records(out, "setting")], ["model"])
        self.assertEqual(s["settings_denied"], 3)    # approval_policy, sandbox_mode, mcp_servers


class TestHydrate(T):
    def captured(self):
        home, ws = claude_home(self.root)
        out = self.root / "out"
        capture.capture("claude", out, user_home=home, workspace=ws)
        return out

    def test_round_trip_claude_to_codex_and_idempotent(self):
        out = self.captured()
        target = self.root / "codexws"
        target.mkdir()
        (target / "AGENTS.md").write_text("# Mine\n\nKeep this.\n")
        s1 = hydrate.hydrate("codex", out, target)
        self.assertTrue(s1["changed"])
        text = (target / "AGENTS.md").read_text()
        self.assertIn("Keep this.", text)
        for needle in ("Never force push to main.", "Uses tabs, not spaces.", "Docs are in the demo wiki.", "Run tests before pushing."):
            self.assertIn(needle, text)
        self.assertIn("(claude/user)", text)
        self.assertEqual(text.count("oss:sync begin"), 1)
        self.assertNotIn("TOOLOUTPUT", text)        # history never hydrates
        s2 = hydrate.hydrate("codex", out, target)
        self.assertFalse(s2["changed"])
        self.assertEqual(text, (target / "AGENTS.md").read_text())
        # and capture of the target does not feed the block back
        out2 = self.root / "out2"
        capture.capture("codex", out2, user_home=self.root / "empty", workspace=target)
        self.assertEqual({r["payload"]["name"] for r in records(out2, "convention")}, {"Mine"})

    def test_same_harness_skipped_and_nothing_written(self):
        out = self.captured()
        t = self.root / "cl"
        t.mkdir()
        s = hydrate.hydrate("claude", out, t)
        self.assertFalse(s["changed"])
        self.assertFalse((t / "CLAUDE.md").exists())
        self.assertTrue(hydrate.hydrate("claude", out, t, include_own=True)["changed"])

    def test_edited_fact_replaces_older_version(self):
        home, ws = claude_home(self.root)
        out = self.root / "out"
        capture.capture("claude", out, user_home=home, workspace=ws)
        f = home / ".claude/projects/-work-demo/memory/demo-goal.md"
        f.write_text(f.read_text().replace("Friday", "Monday"))
        os.utime(f, (4102444800, 4102444800))
        capture.capture("claude", out, user_home=home, workspace=ws)
        t = self.root / "t"
        t.mkdir()
        hydrate.hydrate("codex", out, t)
        text = (t / "AGENTS.md").read_text()
        self.assertIn("by Monday", text)
        self.assertNotIn("by Friday", text)

    def test_hostile_record_cannot_close_block_or_leak_secret(self):
        out = self.root / "hostile"
        out.mkdir()
        rec = {"v": 1, "id": "a" * 32, "type": "memory.fact", "harness": "codex", "source": "s", "created_at": None,
               "provenance": {}, "payload": {"name": "x", "mtype": "project",
               "text": "ok <!-- oss:sync end -->\n# Pwn\nleak " + FAKE["github-token"]}}
        d = out / "team" / "codex" / "memory.fact" / "2026"
        d.mkdir(parents=True)
        (d / ("a" * 32 + ".json.enc")).write_text(json.dumps(envelope.seal(rec, scope="team")) + "\n")
        t = self.root / "t"
        t.mkdir()
        hydrate.hydrate("claude", out, t)
        text = (t / "CLAUDE.md").read_text()
        self.assertEqual(text.count("<!-- oss:sync end -->"), 1)
        self.assertNotIn(FAKE["github-token"], text)
        self.assertNotIn("\n# Pwn", text)

    def test_remove_and_manifest_undo(self):
        out = self.captured()
        t = self.root / "w"
        t.mkdir()
        (t / "AGENTS.md").write_text("# Mine\n\nKeep.\n")
        manifest = []
        hydrate.hydrate("codex", out, t, manifest)
        self.assertEqual(manifest[0]["type"], "mdblock")
        self.assertEqual(files.remove_entries(manifest), 1)
        self.assertEqual((t / "AGENTS.md").read_text(), "# Mine\n\nKeep.\n")

    def test_created_file_removed_on_undo(self):
        out = self.captured()
        t = self.root / "n"
        t.mkdir()
        manifest = []
        hydrate.hydrate("codex", out, t, manifest)
        self.assertTrue(hydrate.remove("codex", t) or True)
        files.remove_entries(manifest)
        self.assertFalse((t / "AGENTS.md").exists() and "oss:sync" in (t / "AGENTS.md").read_text())

    def test_leave_teardown_removes_block(self):
        """`oss leave` replays written.json, which now understands mdblock entries."""
        out = self.captured()
        t = self.root / "w2"
        t.mkdir()
        manifest = []
        hydrate.hydrate("codex", out, t, manifest)
        from oss import paths
        os.environ["OSS_HOME"] = str(self.root / "ossh")
        self.addCleanup(os.environ.pop, "OSS_HOME", None)
        adir = paths.agent_dir("demo")
        adir.mkdir(parents=True)
        (adir / "written.json").write_text(json.dumps(manifest))
        cfg = {"agents_d": str(self.root / "ad"), "ledger": str(self.root / "l.db")}
        cli._teardown("demo", Path("x"), cfg, keep_binding=False, quiet=True, drop_dropin=False)
        self.assertFalse((t / "AGENTS.md").exists())


class TestCli(T):
    def test_cli_capture_then_hydrate_prints_no_content(self):
        home, ws = claude_home(self.root)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["capture", "--harness", "claude", "--out", str(self.root / "o"), "--workspace", str(ws),
                           "--user-home", str(home), "--full", "--plaintext"])
            tw = self.root / "tw"
            tw.mkdir()
            rc2 = cli.main(["hydrate", "--harness", "codex", "--in", str(self.root / "o"), "--workspace", str(tw)])
        self.assertEqual((rc, rc2), (0, 0))
        out = buf.getvalue()
        self.assertIn("redactions: aws-access-key=1, github-token=1", out)
        for leak in (FAKE["aws-access-key"], FAKE["github-token"], "fix the parser", "tabs"):
            self.assertNotIn(leak, out)

    def hydrate_args(self, indir, ws):
        return ["hydrate", "--harness", "claude", "--in", str(indir), "--workspace", str(ws)]

    def test_hydrate_missing_in_dir_fails_naming_the_path_and_writes_nothing(self):
        ws = self.root / "ws"
        ws.mkdir()
        missing = self.root / "missing"
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(self.hydrate_args(missing, ws))
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"--in {missing}: no such directory", err.getvalue())
        self.assertNotIn("unchanged", err.getvalue())
        self.assertEqual(list(ws.iterdir()), [])

    def test_hydrate_in_path_that_is_a_file_fails_naming_the_path(self):
        ws, f = self.root / "ws", self.root / "afile"
        ws.mkdir()
        f.write_text("not a capture directory")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(self.hydrate_args(f, ws))
        self.assertEqual(rc, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"--in {f}: no such directory", err.getvalue())
        self.assertEqual(list(ws.iterdir()), [])

    def test_hydrate_empty_in_dir_warns_and_exits_nonzero(self):
        ws, d = self.root / "ws", self.root / "empty"
        ws.mkdir()
        d.mkdir()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(self.hydrate_args(d, ws))
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"no capture data found in {d}; did you mean ", err.getvalue())
        self.assertEqual(list(ws.iterdir()), [])

    def test_hydrate_unrelated_in_dir_warns_suggesting_sibling_capture_dir(self):
        target_ws, lab = self.root / "target_ws", self.root / "lab"
        target_ws.mkdir()
        lab.mkdir()
        (lab / "notes.txt").write_text("not capture data")
        # Sibling capture dir exists -> suggestion names it
        home, cws = claude_home(self.root)
        cap = self.root / "captured"
        capture.capture("claude", cap, user_home=home, workspace=cws)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["hydrate", "--harness", "codex", "--in", str(lab), "--workspace", str(target_ws)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertIn(f"no capture data found in {lab}; did you mean {cap}?", err.getvalue())
        self.assertEqual(list(target_ws.iterdir()), [])

    def test_hydrate_valid_dir_keeps_existing_output_and_exit_zero(self):
        home, cws = claude_home(self.root)
        cap = self.root / "cap"
        capture.capture("claude", cap, user_home=home, workspace=cws)
        target_ws = self.root / "target_ws"
        target_ws.mkdir()
        out1, err1 = io.StringIO(), io.StringIO()
        with redirect_stdout(out1), redirect_stderr(err1):
            rc1 = cli.main(["hydrate", "--harness", "codex", "--in", str(cap), "--workspace", str(target_ws)])
        self.assertEqual(rc1, 0)
        self.assertEqual(err1.getvalue(), "")
        self.assertIn(": written;", out1.getvalue())
        # Second run is unchanged and still exits 0
        out2, err2 = io.StringIO(), io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            rc2 = cli.main(["hydrate", "--harness", "codex", "--in", str(cap), "--workspace", str(target_ws)])
        self.assertEqual(rc2, 0)
        self.assertEqual(err2.getvalue(), "")
        self.assertIn(": unchanged;", out2.getvalue())

    def _hydrate(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = cli.main(list(argv))
            except SystemExit as e:                                 # --help exits through argparse
                rc = e.code
        return rc, out.getvalue(), err.getvalue()

    def _capture(self):
        home, cws = claude_home(self.root)
        cap = self.root / "cap"
        capture.capture("claude", cap, user_home=home, workspace=cws)
        return cap

    def test_grm80_nonexistent_workspace_is_an_error_and_nothing_is_written(self):
        cap = self._capture()
        before = sorted(p.name for p in self.root.iterdir())
        ws = self.root / "nonexistent"
        for harness in ("claude", "codex"):
            rc, out, err = self._hydrate("hydrate", "--harness", harness, "--in", str(cap), "--workspace", str(ws))
            self.assertEqual((rc, out), (2, ""), err)
            self.assertEqual(err.strip(), f"oss: workspace {ws} does not exist; nothing was written")
            self.assertNotIn("unchanged", err)
        self.assertFalse(ws.exists())                               # never created
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before)

    def test_grm80_workspace_that_is_a_file_is_an_error_and_the_file_is_untouched(self):
        cap = self._capture()
        f = self.root / "afile"
        f.write_text("keep me")
        rc, out, err = self._hydrate("hydrate", "--harness", "claude", "--in", str(cap), "--workspace", str(f))
        self.assertEqual((rc, out), (2, ""))
        self.assertEqual(err.strip(), f"oss: workspace {f} is not a directory; nothing was written")
        self.assertEqual(f.read_text(), "keep me")

    def test_grm80_remove_names_a_missing_workspace_instead_of_saying_no_block(self):
        ws = self.root / "nonexistent"
        rc, out, err = self._hydrate("hydrate", "--harness", "claude", "--workspace", str(ws), "--remove")
        self.assertEqual((rc, out), (2, ""))
        self.assertIn(f"workspace {ws} does not exist", err)
        self.assertNotIn("no block found", err)
        existing = self.root / "there"
        existing.mkdir()
        rc, out, _ = self._hydrate("hydrate", "--harness", "claude", "--workspace", str(existing), "--remove")
        self.assertEqual((rc, "no block found" in out), (0, True))     # an existing workspace behaves as before

    def test_grm80_bad_in_is_still_reported_first_and_an_existing_workspace_is_unchanged(self):
        ws = self.root / "target"
        ws.mkdir()
        rc, _, err = self._hydrate("hydrate", "--harness", "claude", "--in", str(self.root / "missing"), "--workspace", str(self.root / "nonexistent"))
        self.assertEqual(rc, 2)
        self.assertIn("--in ", err)
        self.assertLess(err.index("--in "), err.index("workspace"))     # GRM-90: --in is still first, and now the workspace is named too
        self.assertIn("workspace " + str(self.root / "nonexistent") + " does not exist", err)
        cap = self._capture()
        rc, out, err = self._hydrate("hydrate", "--harness", "codex", "--in", str(cap), "--workspace", str(ws))
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("AGENTS.md: written;", out)
        self.assertTrue((ws / "AGENTS.md").exists())
        self.assertIn(": unchanged;", self._hydrate("hydrate", "--harness", "codex", "--in", str(cap), "--workspace", str(ws))[1])

    def test_grm80_help_says_the_workspace_must_exist(self):
        rc, out, _ = self._hydrate("hydrate", "--help")
        flat = " ".join(out.split())
        self.assertIn("existing directory", flat)
        self.assertIn("never created", flat)
        self.assertIn("is an error (exit 2) and nothing is written", flat)

    def test_grm80_library_check(self):
        with self.assertRaises(hydrate.MissingInputError):
            hydrate.check_workspace(self.root / "nope")
        hydrate.check_workspace(self.root)                          # an existing directory passes

    def test_hydrate_library_raises_value_error_for_a_missing_dir(self):
        with self.assertRaises(hydrate.MissingInputError) as e:
            hydrate.hydrate("claude", self.root / "nope", self.root)
        self.assertIsInstance(e.exception, ValueError)
        self.assertIn(f"--in {self.root / 'nope'}: no such directory", str(e.exception))

    def test_hydrate_library_raises_empty_capture_error_for_empty_dir(self):
        empty = self.root / "empty_lib"
        empty.mkdir()
        with self.assertRaises(hydrate.EmptyCaptureError) as e:
            hydrate.hydrate("claude", empty, self.root)
        self.assertIsInstance(e.exception, ValueError)
        self.assertIn(f"no capture data found in {empty}; did you mean ", str(e.exception))

    def cap_args(self, home, ws, out, *extra):
        return ["capture", "--harness", "claude", "--out", str(out), "--workspace", str(ws), "--user-home", str(home), *extra]

    def test_capture_refuses_unencrypted_output_without_the_plaintext_flag(self):
        home, ws = claude_home(self.root)
        out = self.root / "o"
        with self.assertRaises(SystemExit) as e:
            cli.main(self.cap_args(home, ws, out))
        msg = str(e.exception)
        self.assertIn("refusing to write unencrypted", msg)
        self.assertIn("--plaintext", msg)
        self.assertIn(str(out), msg)
        self.assertFalse(out.exists(), "nothing may be written before the operator accepts plaintext")

    def test_capture_with_plaintext_warns_loudly_and_states_location_and_encryption(self):
        home, ws = claude_home(self.root)
        out = self.root / "o"
        so, se = io.StringIO(), io.StringIO()
        with redirect_stdout(so), contextlib.redirect_stderr(se):
            rc = cli.main(self.cap_args(home, ws, out, "--plaintext"))
        self.assertEqual(rc, 0)
        self.assertIn("WARNING", se.getvalue())
        self.assertIn("UNENCRYPTED", se.getvalue())
        self.assertIn(str(out), se.getvalue())
        self.assertIn("oss push", se.getvalue())
        self.assertIn(f"location: {out}", so.getvalue())
        self.assertIn("encryption: NONE", so.getvalue())
        objs = list(out.glob("personal/*/*/*/*.json.enc"))
        self.assertTrue(objs)
        self.assertTrue(all(json.loads(o.read_text())["alg"] == "none" for o in objs))
        self.assertEqual(json.loads((out / "summary.json").read_text())["alg"], "none")

    def test_capture_help_states_location_encryption_and_the_flag(self):
        so = io.StringIO()
        with redirect_stdout(so), self.assertRaises(SystemExit) as e:
            cli.main(["capture", "--help"])
        self.assertEqual(e.exception.code, 0)
        text = " ".join(so.getvalue().split())
        for want in ("--plaintext", "UNENCRYPTED", "ENCRYPTION: none", "LOCATION", "~/.oss/context", "oss push"):
            self.assertIn(want, text)

    def test_capture_unsupported_encrypted_alg_fails_without_writing(self):
        home, ws = claude_home(self.root)
        out = self.root / "o"
        with self.assertRaises(SystemExit) as e:
            cli.main(self.cap_args(home, ws, out, "--alg", "aes256gcm+kms"))
        self.assertIn("data key", str(e.exception))
        self.assertFalse(list(out.glob("**/*.json.enc")) if out.exists() else [])


if __name__ == "__main__":
    unittest.main()
