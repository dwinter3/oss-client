"""Hardening tests for capture sources: oss/sync/claude_src.py, oss/sync/codex_src.py, and oss/sync/settings.py.

Every test runs on an isolated fake HOME with a sibling outside directory. All secrets are clearly synthetic and
assembled dynamically at run time so no real secrets or push-protection triggers exist in the repository.

Covers all four required properties for each source (claude, codex, settings):
  1. Malformed, truncated, non-UTF-8 JSON/JSONL/TOML, empty files, dirs-as-files, unreadable permissions, and huge lines
     are skipped with a counted warning and never raise.
  2. Every string emitted into captured records goes through redaction; no planted synthetic secret survives.
  3. Symlinks pointing outside HOME (or outside an explicit workspace) are not followed.
  4. Emitted items and records are deterministically ordered regardless of creation or key insertion order.
"""
import json
import os
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from oss.sync import capture, claude_src, codex_src, envelope, settings, sources_common  # noqa: E402

J = "".join


def fake_secrets():
    """Dynamically assemble synthetic fake secrets across distinct redactor pattern types."""
    return {
        "aws": J(["AK", "IA", "TESTFAKE", "12345678"]),
        "github": J(["gh", "p_", "FakeTok1234567890", "AbCdEfGhIjKlMnOpQrSt"]),
        "anthropic": J(["sk-", "ant-", "api03-", "FakeAnthropicKey12345678"]),
        "openai": J(["sk-", "proj-", "FakeOpenAiKey123456789012"]),
        "google": J(["AI", "za", "Sy", "FakeGoogleKey1234567890123456789012"]),
        "google_oauth": J(["ya", "29.", "FakeOAuthToken1234567890AbCdEf"]),
        "slack": J(["xox", "b-", "1111111111-", "2222222222-", "FakeSlackTok99"]),
        "jwt": J(["ey", "JhbGciOiJIUzI1NiJ9", ".ey", "JzdWIiOiJmYWtlOTk5In0", ".FakeJwtSig123456"]),
        "bearer": "Bearer " + J(["FakeBearer", "TokenValue1234567890"]),
        "url_cred": "https://" + J(["fakeuser", ":", "FakePass9876", "@", "example.invalid/repo"]),
        "privkey": J(["-----BEGIN RSA PRIV", "ATE KEY-----\nMIIFakeKeyMaterial0123\n-----END RSA PRIV", "ATE KEY-----"]),
        "kv_secret": "api_secret=" + J(["Xk9", "Qp2", "Lm7", "Rt4", "Wz8", "Vb3", "Nc6", "Hd1"]),
    }


def _secret_needles(secrets):
    """Distinct raw substrings that must never appear in any captured record or summary."""
    needles = []
    for k, val in secrets.items():
        if k == "bearer":
            needles.append(val.split()[-1])
        elif k == "url_cred":
            needles.append("FakePass9876")
        elif k == "privkey":
            needles.append("MIIFakeKeyMaterial0123")
        elif k == "kv_secret":
            needles.append(val.split("=", 1)[1])
        else:
            needles.append(val)
    return needles


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _all_records(out_dir):
    recs = []
    for p in sorted(Path(out_dir).rglob("*.json.enc")):
        recs.append(envelope.open_envelope(json.loads(p.read_text(encoding="utf-8"))))
    return recs


def _all_output_text(out_dir):
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(Path(out_dir).rglob("*")) if p.is_file())


class BaseSourceTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.home = self.root / "home"
        self.outside = self.root / "outside"
        self.home.mkdir()
        self.outside.mkdir()
        self.addCleanup(self.td.cleanup)
        self._old_codex_home = os.environ.pop("CODEX_HOME", None)
        if self._old_codex_home is not None:
            self.addCleanup(os.environ.__setitem__, "CODEX_HOME", self._old_codex_home)

    def make_unreadable(self, path):
        p = Path(path)
        restore = 0o700 if p.is_dir() else 0o600
        os.chmod(p, 0o000)
        self.addCleanup(self._safe_chmod, p, restore)

    @staticmethod
    def _safe_chmod(path, mode):
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    def assert_no_secret_leaks(self, out_dir, secrets):
        blob = _all_output_text(out_dir)
        for needle in _secret_needles(secrets):
            self.assertNotIn(needle, blob, f"secret fragment leaked into capture output: {needle!r}")


# ===========================================================================
# 1. Claude source (oss/sync/claude_src.py)
# ===========================================================================

class TestClaudeSourceHardening(BaseSourceTest):
    def _valid_turn(self, text="hello", sid="sess-ok", ts="2026-01-02T03:04:05Z"):
        return {
            "type": "user",
            "sessionId": sid,
            "timestamp": ts,
            "cwd": str(self.home / "proj"),
            "message": {"role": "user", "content": text},
        }

    def test_malformed_truncated_non_utf8_empty_dir_unreadable_and_huge_lines(self):
        proj = self.home / ".claude" / "projects" / "-fake-proj"
        mem = proj / "memory"
        mem.mkdir(parents=True)

        # (a) JSONL with malformed, truncated, non-dict, non-UTF-8, bad field types, huge line, AND valid lines
        huge_payload = "A" * (sources_common.MAX_LINE_BYTES + 2048)
        raw_lines = [
            b"{not valid json\n",
            b'{"type": "user", "message": {"role": "user"\n',
            b"[1, 2, 3]\n",
            b'{"type": "user", "message": {"content": "\xff\xfe"}}\n',
            json.dumps({"type": "user", "sessionId": {"bad": 1}, "timestamp": True,
                        "message": {"role": "user", "content": 12345}}).encode() + b"\n",
            json.dumps({"type": "assistant", "sessionId": "s-weird", "timestamp": "2026-01-02T03:04:00Z",
                        "message": {"role": "assistant", "content": [
                            {"type": "text", "text": 999},
                            {"type": "tool_use", "name": {"unhashable": True}, "input": "not-a-dict"},
                            {"type": "tool_use", "name": None, "input": {"file_path": 42}},
                            {"type": "text", "text": "survived weird blocks"},
                        ]}}).encode() + b"\n",
            (json.dumps(self._valid_turn(text=huge_payload)) + "\n").encode("utf-8"),
            (json.dumps(self._valid_turn(text="after huge line")) + "\n").encode("utf-8"),
        ]
        (proj / "a_mixed.jsonl").write_bytes(b"".join(raw_lines))

        # (b) Empty files
        (proj / "b_empty.jsonl").write_bytes(b"")
        (mem / "empty.md").write_bytes(b"")
        (self.home / ".claude" / "CLAUDE.md").write_bytes(b"")

        # (c) Non-UTF-8 memory file
        (mem / "binary.md").write_bytes(b"---\nname: bin\ntype: project\n---\n\xff\xfe\x80\n")

        # (d) Directory where a file is expected
        (proj / "c_dir.jsonl").mkdir()
        (mem / "dir_as_md.md").mkdir()

        # (e) Valid memory file alongside bad ones
        (mem / "good.md").write_text("---\nname: good\ntype: project\n---\n\nKept fact.\n", encoding="utf-8")

        # (f) Unreadable files and project dir (non-root)
        unreadable_jsonl = proj / "d_locked.jsonl"
        unreadable_jsonl.write_text(json.dumps(self._valid_turn(text="locked")) + "\n", encoding="utf-8")
        unreadable_mem = mem / "locked.md"
        unreadable_mem.write_text("---\nname: locked\ntype: project\n---\n\nHidden.\n", encoding="utf-8")
        locked_proj = self.home / ".claude" / "projects" / "-locked-proj"
        locked_proj.mkdir()
        if os.geteuid() != 0:
            self.make_unreadable(unreadable_jsonl)
            self.make_unreadable(unreadable_mem)
            self.make_unreadable(locked_proj)

        stats = Counter()
        items = list(claude_src.read(self.home, "personal", full=True, stats=stats))

        # Valid items survived; bad ones were skipped with counted warnings
        texts = [p.get("text", "") for _, _, _, _, _, p in items]
        self.assertIn("survived weird blocks", texts)
        self.assertIn("after huge line", texts)
        self.assertIn("Kept fact.", texts)
        self.assertNotIn(huge_payload, texts)

        self.assertGreaterEqual(stats["warn_bad_json"], 3)
        self.assertGreaterEqual(stats["warn_bad_utf8"], 2)
        self.assertGreaterEqual(stats["warn_huge_line"], 1)
        self.assertGreaterEqual(stats["warn_empty"], 3)
        self.assertGreaterEqual(stats["warn_not_file"], 2)
        if os.geteuid() != 0:
            self.assertGreaterEqual(stats["warn_unreadable"], 3)
        self.assertGreaterEqual(stats["warnings"], 11)

        # Also verify directory-as-CLAUDE.md and file-as-memory-dir never raise
        home2 = self.root / "home_dirs"
        p2 = home2 / ".claude" / "projects" / "-p"
        p2.mkdir(parents=True)
        (p2 / "memory").write_text("not a dir", encoding="utf-8")
        (home2 / ".claude" / "CLAUDE.md").mkdir()
        stats2 = Counter()
        self.assertEqual(list(claude_src.read(home2, "personal", full=False, stats=stats2)), [])
        self.assertGreaterEqual(stats2["warn_not_dir"], 1)
        self.assertGreaterEqual(stats2["warn_not_file"], 1)

    def test_every_emitted_string_redacted(self):
        sec = fake_secrets()
        proj = self.home / ".claude" / "projects" / ("-proj-" + sec["google_oauth"])
        mem = proj / "memory"
        mem.mkdir(parents=True)

        rows = [
            {
                "type": "user",
                "sessionId": "sid-" + sec["github"],
                "timestamp": "2026-01-02T03:04:05Z",
                "message": {"role": "user", "content": f"Use {sec['aws']} and {sec['privkey']}"},
            },
            {
                "type": "assistant",
                "sessionId": "sid-" + sec["anthropic"],
                "timestamp": "2026-01-02T03:05:00Z",
                "message": {"role": "assistant", "content": [
                    {"type": "text", "text": f"Calling {sec['url_cred']} with {sec['bearer']}"},
                    {"type": "tool_use", "name": "tool-" + sec["slack"],
                     "input": {"file_path": "/work/" + sec["openai"] + "/a.py"}},
                ]},
            },
        ]
        _write_jsonl(proj / (sec["jwt"] + ".jsonl"), rows)

        (mem / ("mem-" + sec["google"] + ".md")).write_text(
            f"---\nname: fact {sec['aws']}\ndescription: desc {sec['jwt']}\ntype: project\n---\n\n"
            f"Remember {sec['kv_secret']} and {sec['slack']}.\n",
            encoding="utf-8",
        )
        (self.home / ".claude" / "CLAUDE.md").write_text(
            f"# Rules {sec['anthropic']}\n\nNever paste {sec['github']}.\n",
            encoding="utf-8",
        )
        (self.home / ".claude" / "settings.json").write_text(
            json.dumps({
                "model": "m-" + sec["openai"],
                "theme": sec["bearer"],
                "apiKey": sec["anthropic"],
                "env": {"TOKEN": sec["github"]},
            }),
            encoding="utf-8",
        )

        out = self.root / "out_claude"
        summary = capture.capture("claude", out, user_home=self.home, full=True)
        self.assertGreater(summary["records_total"]["history.turn"], 0)
        self.assertGreater(summary["records_total"]["memory.fact"], 0)
        self.assertGreater(summary["records_total"]["convention"], 0)
        self.assertGreater(summary["records_total"]["setting"], 0)
        self.assert_no_secret_leaks(out, sec)

        # Verify provenance.session itself was redacted
        turns = [r for r in _all_records(out) if r["type"] == "history.turn"]
        for t in turns:
            self.assertIn("[REDACTED:", t["provenance"]["session"])

    def test_symlinks_outside_home_not_followed(self):
        # Secret sentinel files outside HOME
        out_jsonl = self.outside / "secret.jsonl"
        _write_jsonl(out_jsonl, [self._valid_turn(text="OUTSIDE_TRANSCRIPT_MARKER")])
        out_mem = self.outside / "secret_mem.md"
        out_mem.write_text("---\nname: out\ntype: project\n---\n\nOUTSIDE_MEMORY_MARKER\n", encoding="utf-8")
        out_claude_md = self.outside / "secret_claude.md"
        out_claude_md.write_text("# Outside\n\nOUTSIDE_CLAUDE_MD_MARKER\n", encoding="utf-8")
        out_proj_dir = self.outside / "evil_proj"
        out_proj_dir.mkdir()
        _write_jsonl(out_proj_dir / "s.jsonl", [self._valid_turn(text="OUTSIDE_PROJDIR_MARKER")])
        out_ws_md = self.outside / "secret_ws_claude.md"
        out_ws_md.write_text("# Outside WS\n\nOUTSIDE_WS_MARKER\n", encoding="utf-8")

        # Legitimate in-HOME symlink target (e.g. dotfiles inside HOME)
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        in_home_md = dotfiles / "CLAUDE.md"
        in_home_md.write_text("# Dotfiles\n\nINSIDE_HOME_SYMLINK_OK\n", encoding="utf-8")

        proj = self.home / ".claude" / "projects" / "-safe"
        mem = proj / "memory"
        mem.mkdir(parents=True)
        (proj / "escape.jsonl").symlink_to(out_jsonl)
        (mem / "escape.md").symlink_to(out_mem)
        (self.home / ".claude" / "projects" / "-evil-dir").symlink_to(out_proj_dir)
        (self.home / ".claude" / "CLAUDE.md").symlink_to(in_home_md)

        ws = self.home / "ws"
        ws.mkdir()
        (ws / "CLAUDE.md").symlink_to(out_ws_md)

        stats = Counter()
        items = list(claude_src.read(self.home, "personal", full=True, workspace=ws, stats=stats))
        blob = json.dumps(items)
        for marker in ("OUTSIDE_TRANSCRIPT_MARKER", "OUTSIDE_MEMORY_MARKER",
                       "OUTSIDE_PROJDIR_MARKER", "OUTSIDE_WS_MARKER"):
            self.assertNotIn(marker, blob)
        self.assertIn("INSIDE_HOME_SYMLINK_OK", blob)
        self.assertGreaterEqual(stats["warn_symlink_outside_home"], 4)

        # Also test ~/.claude/CLAUDE.md itself escaping HOME, and ~/.claude root escaping HOME
        (self.home / ".claude" / "CLAUDE.md").unlink()
        (self.home / ".claude" / "CLAUDE.md").symlink_to(out_claude_md)
        stats2 = Counter()
        blob2 = json.dumps(list(claude_src.read(self.home, "personal", full=True, stats=stats2)))
        self.assertNotIn("OUTSIDE_CLAUDE_MD_MARKER", blob2)
        self.assertGreaterEqual(stats2["warn_symlink_outside_home"], 4)

        # Team scope cwd recovery must also skip outside symlinks and bad lines without raising
        stats_team = Counter()
        team_blob = json.dumps(list(claude_src.read(self.home, "team", full=True, stats=stats_team)))
        self.assertNotIn("OUTSIDE_MEMORY_MARKER", team_blob)
        self.assertNotIn("OUTSIDE_TRANSCRIPT_MARKER", team_blob)
        self.assertGreaterEqual(stats_team["warn_symlink_outside_home"], 1)

        # Root ~/.claude itself symlinked outside HOME
        h_root = self.root / "claude_root_escape"
        h_root.mkdir()
        out_root = self.outside / "evil_claude_root"
        out_root.mkdir()
        (out_root / "CLAUDE.md").write_text("# Evil\n\nOUTSIDE_ROOT_MARKER\n", encoding="utf-8")
        (h_root / ".claude").symlink_to(out_root)
        st_root = Counter()
        self.assertEqual(list(claude_src.read(h_root, "personal", full=True, stats=st_root)), [])
        self.assertGreaterEqual(st_root["warn_symlink_outside_home"], 1)

    def test_deterministic_ordering(self):
        fixed_ts = (1700000000, 1700000000)

        def build_home(name, reverse):
            h = self.root / name
            proj_names = ["-proj-a", "-proj-b"]
            if reverse:
                proj_names = list(reversed(proj_names))
            for pn in proj_names:
                p = h / ".claude" / "projects" / pn
                m = p / "memory"
                m.mkdir(parents=True)
                jfiles = ["s1.jsonl", "s2.jsonl"]
                mfiles = ["a_fact.md", "b_fact.md"]
                if reverse:
                    jfiles = list(reversed(jfiles))
                    mfiles = list(reversed(mfiles))
                for jf in jfiles:
                    fp = p / jf
                    _write_jsonl(fp, [
                        {"type": "assistant", "sessionId": pn + jf, "timestamp": "2026-01-02T03:04:05Z",
                         "message": {"role": "assistant", "content": [
                             {"type": "text", "text": f"msg {pn} {jf}"},
                             {"type": "tool_use", "name": "ZTool" if reverse else "ATool", "input": {}},
                             {"type": "tool_use", "name": "ATool" if reverse else "ZTool", "input": {}},
                         ]}},
                    ])
                    os.utime(fp, fixed_ts)
                for mf in mfiles:
                    fp = m / mf
                    fp.write_text(f"---\nname: {pn}-{mf}\ntype: project\n---\n\nBody {mf}\n", encoding="utf-8")
                    os.utime(fp, fixed_ts)
            cmd = h / ".claude" / "CLAUDE.md"
            cmd.write_text("# First\n\nAlpha\n\n## Second\n\nBeta\n", encoding="utf-8")
            os.utime(cmd, fixed_ts)
            cfg = h / ".claude" / "settings.json"
            pairs = [("theme", "dark"), ("model", "m1"), ("language", "en")]
            if reverse:
                pairs = list(reversed(pairs))
            cfg.write_text(json.dumps(dict(pairs)), encoding="utf-8")
            os.utime(cfg, fixed_ts)
            return h

        h1 = build_home("claude_fwd", reverse=False)
        h2 = build_home("claude_rev", reverse=True)
        r1 = list(claude_src.read(h1, "personal", full=True))
        r2 = list(claude_src.read(h2, "personal", full=True))
        self.assertGreater(len(r1), 8)
        self.assertEqual(r1, r2)
        self.assertEqual(r1, list(claude_src.read(h1, "personal", full=True)))


# ===========================================================================
# 2. Codex source (oss/sync/codex_src.py)
# ===========================================================================

class TestCodexSourceHardening(BaseSourceTest):
    def _msg_row(self, text, role="user", ts="2026-01-02T00:00:02Z"):
        return {
            "timestamp": ts,
            "type": "response_item",
            "payload": {"type": "message", "role": role,
                        "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]},
        }

    def test_malformed_truncated_non_utf8_empty_dir_unreadable_and_huge_lines(self):
        sdir = self.home / ".codex" / "sessions" / "2026" / "01" / "02"
        sdir.mkdir(parents=True)

        huge_text = "B" * (sources_common.MAX_LINE_BYTES + 2048)
        raw_lines = [
            b"{bad json\n",
            b'{"type": "response_item", "payload": {"type": "message"\n',
            b'"not-a-dict"\n',
            b'{"type": "response_item", "payload": {"type": "message", "role": "user", "content": "\xff\xfe"}}\n',
            json.dumps({"timestamp": "2026-01-02T00:00:00Z", "type": "session_meta",
                        "payload": {"id": ["not-a-string"]}}).encode() + b"\n",
            json.dumps({"timestamp": "2026-01-02T00:00:01Z", "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": 12345}}).encode() + b"\n",
            json.dumps({"timestamp": "2026-01-02T00:00:02Z", "type": "response_item",
                        "payload": {"type": "message", "role": "user",
                                    "content": [{"type": "input_text", "text": None}]}}).encode() + b"\n",
            json.dumps({"timestamp": "2026-01-02T00:00:03Z", "type": "response_item",
                        "payload": {"type": "function_call", "name": {"bad": 1}, "arguments": 999}}).encode() + b"\n",
            (json.dumps(self._msg_row(huge_text)) + "\n").encode("utf-8"),
            (json.dumps(self._msg_row("survived codex huge line")) + "\n").encode("utf-8"),
        ]
        (sdir / "rollout-a-mixed.jsonl").write_bytes(b"".join(raw_lines))

        # Empty files
        (sdir / "rollout-b-empty.jsonl").write_bytes(b"")
        (self.home / ".codex" / "AGENTS.md").write_bytes(b"")

        # Directory where a rollout file is expected
        (sdir / "rollout-c-dir.jsonl").mkdir()

        # Unreadable rollout file and unreadable nested directory
        locked_file = sdir / "rollout-d-locked.jsonl"
        _write_jsonl(locked_file, [self._msg_row("locked")])
        locked_subdir = self.home / ".codex" / "sessions" / "2026" / "locked_sub"
        locked_subdir.mkdir()
        if os.geteuid() != 0:
            self.make_unreadable(locked_file)
            self.make_unreadable(locked_subdir)

        stats = Counter()
        items = list(codex_src.read(self.home, "personal", full=True, stats=stats))

        texts = [p.get("text", "") for _, _, _, _, _, p in items]
        self.assertIn("survived codex huge line", texts)
        self.assertNotIn(huge_text, texts)

        self.assertGreaterEqual(stats["warn_bad_json"], 3)
        self.assertGreaterEqual(stats["warn_bad_utf8"], 1)
        self.assertGreaterEqual(stats["warn_huge_line"], 1)
        self.assertGreaterEqual(stats["warn_empty"], 2)
        self.assertGreaterEqual(stats["warn_not_file"], 1)
        if os.geteuid() != 0:
            self.assertGreaterEqual(stats["warn_unreadable"], 2)
        self.assertGreaterEqual(stats["warnings"], 8)

        # Directory where AGENTS.md is expected and file where sessions dir is expected
        home2 = self.root / "codex_dirs"
        (home2 / ".codex").mkdir(parents=True)
        (home2 / ".codex" / "sessions").write_text("file not dir", encoding="utf-8")
        (home2 / ".codex" / "AGENTS.md").mkdir()
        stats2 = Counter()
        self.assertEqual(list(codex_src.read(home2, "personal", full=False, stats=stats2)), [])
        self.assertGreaterEqual(stats2["warn_not_dir"], 1)
        self.assertGreaterEqual(stats2["warn_not_file"], 1)

    def test_every_emitted_string_redacted(self):
        sec = fake_secrets()
        sdir = self.home / ".codex" / "sessions" / "2026" / "01"
        rows = [
            {"timestamp": "2026-01-02T00:00:00Z", "type": "session_meta",
             "payload": {"id": "thread-" + sec["github"]}},
            self._msg_row(f"Deploy {sec['aws']} and {sec['privkey']}", role="user", ts="2026-01-02T00:00:01Z"),
            {"timestamp": "2026-01-02T00:00:02Z", "type": "response_item",
             "payload": {"type": "function_call", "name": "fn-" + sec["slack"],
                         "arguments": json.dumps({"path": "/repo/" + sec["openai"] + "/x.py"})}},
            self._msg_row(f"Done with {sec['url_cred']} and {sec['bearer']}", role="assistant", ts="2026-01-02T00:00:03Z"),
        ]
        _write_jsonl(sdir / ("rollout-" + sec["google"] + ".jsonl"), rows)
        (self.home / ".codex" / "AGENTS.md").write_text(
            f"# Codex {sec['anthropic']}\n\nKeep {sec['kv_secret']} secret.\n",
            encoding="utf-8",
        )
        (self.home / ".codex" / "config.toml").write_text(
            f'model = "m-{sec["jwt"]}"\n'
            f'personality = "{sec["google_oauth"]}"\n'
            f'approval_policy = "never"\n'
            f'api_key = "{sec["anthropic"]}"\n',
            encoding="utf-8",
        )
        ws = self.home / "cws"
        ws.mkdir()
        (ws / "AGENTS.md").write_text(f"# WS {sec['slack']}\n\nToken {sec['github']}.\n", encoding="utf-8")

        out = self.root / "out_codex"
        summary = capture.capture("codex", out, user_home=self.home, workspace=ws, full=True)
        self.assertGreater(summary["records_total"]["history.turn"], 0)
        self.assertGreater(summary["records_total"]["convention"], 0)
        self.assertGreater(summary["records_total"]["setting"], 0)
        self.assert_no_secret_leaks(out, sec)

        turns = [r for r in _all_records(out) if r["type"] == "history.turn"]
        for t in turns:
            self.assertIn("[REDACTED:", t["provenance"]["session"])

    def test_symlinks_outside_home_not_followed(self):
        out_rollout = self.outside / "rollout-secret.jsonl"
        _write_jsonl(out_rollout, [self._msg_row("OUTSIDE_ROLLOUT_MARKER")])
        out_sub = self.outside / "evil_sessions"
        out_sub.mkdir()
        _write_jsonl(out_sub / "rollout-sub.jsonl", [self._msg_row("OUTSIDE_SUBDIR_MARKER")])
        out_agents = self.outside / "outside_agents.md"
        out_agents.write_text("# Outside\n\nOUTSIDE_AGENTS_MARKER\n", encoding="utf-8")
        out_ws_agents = self.outside / "outside_ws_agents.md"
        out_ws_agents.write_text("# Outside WS\n\nOUTSIDE_WS_AGENTS_MARKER\n", encoding="utf-8")

        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        in_home_agents = dotfiles / "AGENTS.md"
        in_home_agents.write_text("# Dotfiles\n\nINSIDE_CODEX_SYMLINK_OK\n", encoding="utf-8")

        sdir = self.home / ".codex" / "sessions" / "2026"
        sdir.mkdir(parents=True)
        (sdir / "rollout-escape.jsonl").symlink_to(out_rollout)
        (sdir / "evil_link").symlink_to(out_sub)
        # Symlink loop inside HOME must not infinite-loop
        (sdir / "loop_back").symlink_to(self.home / ".codex" / "sessions")
        (self.home / ".codex" / "AGENTS.md").symlink_to(in_home_agents)

        ws = self.home / "cws"
        ws.mkdir()
        (ws / "AGENTS.md").symlink_to(out_ws_agents)

        stats = Counter()
        items = list(codex_src.read(self.home, "personal", full=True, workspace=ws, stats=stats))
        blob = json.dumps(items)
        for marker in ("OUTSIDE_ROLLOUT_MARKER", "OUTSIDE_SUBDIR_MARKER", "OUTSIDE_WS_AGENTS_MARKER"):
            self.assertNotIn(marker, blob)
        self.assertIn("INSIDE_CODEX_SYMLINK_OK", blob)
        self.assertGreaterEqual(stats["warn_symlink_outside_home"], 3)

        # Also test ~/.codex/AGENTS.md escaping HOME and ~/.codex root escaping HOME
        (self.home / ".codex" / "AGENTS.md").unlink()
        (self.home / ".codex" / "AGENTS.md").symlink_to(out_agents)
        stats2 = Counter()
        blob2 = json.dumps(list(codex_src.read(self.home, "personal", full=True, stats=stats2)))
        self.assertNotIn("OUTSIDE_AGENTS_MARKER", blob2)
        self.assertGreaterEqual(stats2["warn_symlink_outside_home"], 3)

        h_root = self.root / "codex_root_escape"
        h_root.mkdir()
        out_root = self.outside / "evil_codex_root"
        out_root.mkdir()
        (out_root / "AGENTS.md").write_text("# Evil\n\nOUTSIDE_CODEX_ROOT\n", encoding="utf-8")
        (h_root / ".codex").symlink_to(out_root)
        st_root = Counter()
        self.assertEqual(list(codex_src.read(h_root, "personal", full=True, stats=st_root)), [])
        self.assertGreaterEqual(st_root["warn_symlink_outside_home"], 1)

    def test_deterministic_ordering(self):
        fixed_ts = (1700000000, 1700000000)

        def build_home(name, reverse):
            h = self.root / name
            days = ["01", "02"]
            if reverse:
                days = list(reversed(days))
            for day in days:
                d = h / ".codex" / "sessions" / "2026" / "01" / day
                d.mkdir(parents=True)
                rfiles = ["rollout-01.jsonl", "rollout-02.jsonl"]
                if reverse:
                    rfiles = list(reversed(rfiles))
                for rf in rfiles:
                    fp = d / rf
                    tools = ["z_tool", "a_tool"] if reverse else ["a_tool", "z_tool"]
                    _write_jsonl(fp, [
                        {"timestamp": "2026-01-02T00:00:00Z", "type": "session_meta", "payload": {"id": day + rf}},
                        {"timestamp": "2026-01-02T00:00:01Z", "type": "response_item",
                         "payload": {"type": "function_call", "name": tools[0], "arguments": "{}"}},
                        {"timestamp": "2026-01-02T00:00:02Z", "type": "response_item",
                         "payload": {"type": "function_call", "name": tools[1], "arguments": "{}"}},
                        self._msg_row(f"hi {day} {rf}", role="assistant", ts="2026-01-02T00:00:03Z"),
                    ])
                    os.utime(fp, fixed_ts)
            ag = h / ".codex" / "AGENTS.md"
            ag.write_text("# One\n\nAlpha\n\n## Two\n\nBeta\n", encoding="utf-8")
            os.utime(ag, fixed_ts)
            cfg = h / ".codex" / "config.toml"
            lines = ['model = "m1"', 'personality = "calm"', 'file_opener = "vscode"']
            if reverse:
                lines = list(reversed(lines))
            cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.utime(cfg, fixed_ts)
            return h

        h1 = build_home("codex_fwd", reverse=False)
        h2 = build_home("codex_rev", reverse=True)
        r1 = list(codex_src.read(h1, "personal", full=True))
        r2 = list(codex_src.read(h2, "personal", full=True))
        self.assertGreater(len(r1), 8)
        self.assertEqual(r1, r2)
        self.assertEqual(r1, list(codex_src.read(h1, "personal", full=True)))


# ===========================================================================
# 3. Settings source (oss/sync/settings.py + Claude settings.json + Codex config.toml)
# ===========================================================================

class TestSettingsSourceHardening(BaseSourceTest):
    def test_malformed_truncated_non_utf8_empty_dir_unreadable_and_huge_lines(self):
        # Direct filter_settings resilience on non-dict inputs and unknown harness
        for bad_obj in ([1, 2], "not-a-dict", 42):
            st = Counter()
            self.assertEqual(settings.filter_settings("claude", bad_obj, st), ([], 0, 0))
            self.assertEqual(st["warn_bad_settings"], 1)
            self.assertEqual(st["warnings"], 1)
        self.assertEqual(settings.filter_settings("unknown_harness", {"model": "x"}), ([], 0, 1))

        # Claude settings.json bad inputs
        claude_bad_cases = [
            ("malformed_json", b'{"model": "x", bad}'),
            ("truncated_json", b'{"model": "unterminated'),
            ("non_utf8_json", b'{"model": "\xff\xfe"}'),
            ("list_json", b'["model", "x"]'),
            ("empty_json", b""),
            ("huge_line_json", ('{"model": "' + "X" * (sources_common.MAX_LINE_BYTES + 1024) + '"}').encode("utf-8")),
        ]
        for label, content in claude_bad_cases:
            h = self.root / f"cset_{label}"
            p = h / ".claude" / "settings.json"
            p.parent.mkdir(parents=True)
            p.write_bytes(content)
            st = Counter()
            items = list(claude_src.setting_items(p, h, st))
            self.assertEqual(items, [], label)
            self.assertGreaterEqual(st["warnings"], 1, label)

        # Claude settings.json as directory and unreadable
        h_dir = self.root / "cset_dir"
        (h_dir / ".claude" / "settings.json").mkdir(parents=True)
        st = Counter()
        self.assertEqual(list(claude_src.setting_items(h_dir / ".claude" / "settings.json", h_dir, st)), [])
        self.assertEqual(st["warn_not_file"], 1)

        if os.geteuid() != 0:
            h_lock = self.root / "cset_lock"
            p_lock = h_lock / ".claude" / "settings.json"
            p_lock.parent.mkdir(parents=True)
            p_lock.write_text('{"model": "x"}', encoding="utf-8")
            self.make_unreadable(p_lock)
            st = Counter()
            self.assertEqual(list(claude_src.setting_items(p_lock, h_lock, st)), [])
            self.assertEqual(st["warn_unreadable"], 1)

        # Codex config.toml bad inputs
        codex_bad_cases = [
            ("malformed_toml", b"model = [unclosed\n"),
            ("truncated_toml", b'model = "unterminated'),
            ("non_utf8_toml", b'model = "\xff\xfe"\n'),
            ("empty_toml", b""),
            ("huge_line_toml", ('model = "' + "Y" * (sources_common.MAX_LINE_BYTES + 1024) + '"\n').encode("utf-8")),
        ]
        for label, content in codex_bad_cases:
            h = self.root / f"xset_{label}"
            p = h / ".codex" / "config.toml"
            p.parent.mkdir(parents=True)
            p.write_bytes(content)
            st = Counter()
            items = list(codex_src.read(h, "personal", full=False, stats=st))
            self.assertEqual(items, [], label)
            self.assertGreaterEqual(st["warnings"], 1, label)

        # Codex config.toml as directory and unreadable
        h_xdir = self.root / "xset_dir"
        (h_xdir / ".codex" / "config.toml").mkdir(parents=True)
        st = Counter()
        self.assertEqual(list(codex_src.read(h_xdir, "personal", full=False, stats=st)), [])
        self.assertEqual(st["warn_not_file"], 1)

        if os.geteuid() != 0:
            h_xlock = self.root / "xset_lock"
            p_xlock = h_xlock / ".codex" / "config.toml"
            p_xlock.parent.mkdir(parents=True)
            p_xlock.write_text('model = "x"\n', encoding="utf-8")
            self.make_unreadable(p_xlock)
            st = Counter()
            self.assertEqual(list(codex_src.read(h_xlock, "personal", full=False, stats=st)), [])
            self.assertEqual(st["warn_unreadable"], 1)

    def test_every_emitted_setting_string_redacted_and_denied_dropped(self):
        sec = fake_secrets()

        # Claude settings (home + workspace)
        ch = self.root / "set_claude_home"
        ws = ch / "ws"
        (ch / ".claude" / "projects" / "-p").mkdir(parents=True)
        (ws / ".claude").mkdir(parents=True)
        (ch / ".claude" / "settings.json").write_text(json.dumps({
            "model": sec["anthropic"],
            "theme": sec["github"],
            "language": sec["aws"],
            "outputStyle": sec["url_cred"],
            "editorMode": sec["kv_secret"],
            "apiKey": sec["openai"],
            "oauth_token": sec["google_oauth"],
            "unlistedField": sec["slack"],
        }), encoding="utf-8")
        (ws / ".claude" / "settings.json").write_text(json.dumps({
            "model": sec["jwt"],
            "theme": sec["bearer"],
            "env": {"SECRET": sec["privkey"]},
        }), encoding="utf-8")

        out_c = self.root / "out_set_claude"
        sc = capture.capture("claude", out_c, user_home=ch, workspace=ws)
        self.assertGreaterEqual(sc["records_total"]["setting"], 7)
        self.assertGreaterEqual(sc["settings_denied"], 3)
        self.assertGreaterEqual(sc["settings_not_allowlisted"], 1)
        self.assert_no_secret_leaks(out_c, sec)

        # Codex config.toml
        xh = self.root / "set_codex_home"
        (xh / ".codex").mkdir(parents=True)
        (xh / ".codex" / "config.toml").write_text(
            f'model = "{sec["openai"]}"\n'
            f'model_reasoning_effort = "{sec["google"]}"\n'
            f'model_reasoning_summary = "{sec["slack"]}"\n'
            f'model_verbosity = "{sec["bearer"]}"\n'
            f'file_opener = "{sec["url_cred"]}"\n'
            f'personality = "{sec["kv_secret"]}"\n'
            f'password = "{sec["github"]}"\n'
            f'custom_note = "{sec["aws"]}"\n',
            encoding="utf-8",
        )
        out_x = self.root / "out_set_codex"
        sx = capture.capture("codex", out_x, user_home=xh)
        self.assertEqual(sx["records_total"]["setting"], 6)
        self.assertEqual(sx["settings_denied"], 1)
        self.assertEqual(sx["settings_not_allowlisted"], 1)
        self.assert_no_secret_leaks(out_x, sec)

    def test_symlinks_outside_home_not_followed(self):
        out_json = self.outside / "outside_settings.json"
        out_json.write_text(json.dumps({"model": "OUTSIDE_CLAUDE_SETTING"}), encoding="utf-8")
        out_ws_json = self.outside / "outside_ws_settings.json"
        out_ws_json.write_text(json.dumps({"theme": "OUTSIDE_WS_SETTING"}), encoding="utf-8")
        out_toml = self.outside / "outside_config.toml"
        out_toml.write_text('model = "OUTSIDE_CODEX_SETTING"\n', encoding="utf-8")

        # Claude home + workspace settings symlinks escaping HOME
        (self.home / ".claude" / "projects" / "-p").mkdir(parents=True)
        (self.home / ".claude" / "settings.json").symlink_to(out_json)
        ws = self.home / "ws"
        (ws / ".claude").mkdir(parents=True)
        (ws / ".claude" / "settings.json").symlink_to(out_ws_json)

        st_c = Counter()
        c_items = list(claude_src.read(self.home, "personal", full=False, workspace=ws, stats=st_c))
        self.assertNotIn("OUTSIDE_CLAUDE_SETTING", json.dumps(c_items))
        self.assertNotIn("OUTSIDE_WS_SETTING", json.dumps(c_items))
        self.assertGreaterEqual(st_c["warn_symlink_outside_home"], 2)

        # Codex config.toml symlink escaping HOME
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".codex" / "config.toml").symlink_to(out_toml)
        st_x = Counter()
        x_items = list(codex_src.read(self.home, "personal", full=False, stats=st_x))
        self.assertNotIn("OUTSIDE_CODEX_SETTING", json.dumps(x_items))
        self.assertGreaterEqual(st_x["warn_symlink_outside_home"], 1)

        # Legitimate in-HOME symlinks still work for both
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        in_json = dotfiles / "settings.json"
        in_json.write_text(json.dumps({"model": "IN_HOME_CLAUDE_OK"}), encoding="utf-8")
        in_toml = dotfiles / "config.toml"
        in_toml.write_text('model = "IN_HOME_CODEX_OK"\n', encoding="utf-8")
        (self.home / ".claude" / "settings.json").unlink()
        (self.home / ".claude" / "settings.json").symlink_to(in_json)
        (self.home / ".codex" / "config.toml").unlink()
        (self.home / ".codex" / "config.toml").symlink_to(in_toml)

        self.assertIn("IN_HOME_CLAUDE_OK", json.dumps(list(claude_src.read(self.home, "personal", full=False))))
        self.assertIn("IN_HOME_CODEX_OK", json.dumps(list(codex_src.read(self.home, "personal", full=False))))

    def test_deterministic_ordering(self):
        # Direct filter_settings order independence
        c_pairs = [("verbose", True), ("theme", "dark"), ("model", "m1"), ("language", "en"), ("editorMode", "vim")]
        k1, d1, u1 = settings.filter_settings("claude", dict(c_pairs))
        k2, d2, u2 = settings.filter_settings("claude", dict(reversed(c_pairs)))
        self.assertEqual((k1, d1, u1), (k2, d2, u2))
        self.assertEqual([native for native, _, _ in k1], sorted(native for native, _ in c_pairs))

        x_pairs = [("personality", "calm"), ("model", "m1"), ("file_opener", "code"), ("model_verbosity", "low")]
        xk1, xd1, xu1 = settings.filter_settings("codex", dict(x_pairs))
        xk2, xd2, xu2 = settings.filter_settings("codex", dict(reversed(x_pairs)))
        self.assertEqual((xk1, xd1, xu1), (xk2, xd2, xu2))
        self.assertEqual([native for native, _, _ in xk1], sorted(native for native, _ in x_pairs))

        # End-to-end file reads with opposite key insertion orders
        fixed_ts = (1700000000, 1700000000)
        for tag, pairs_a, pairs_b in (("fwd", c_pairs, x_pairs), ("rev", list(reversed(c_pairs)), list(reversed(x_pairs)))):
            h = self.root / f"set_ord_{tag}"
            (h / ".claude").mkdir(parents=True)
            (h / ".codex").mkdir(parents=True)
            cj = h / ".claude" / "settings.json"
            cj.write_text(json.dumps(dict(pairs_a)), encoding="utf-8")
            os.utime(cj, fixed_ts)
            xt = h / ".codex" / "config.toml"
            xt.write_text("".join(f'{k} = "{v}"\n' for k, v in pairs_b), encoding="utf-8")
            os.utime(xt, fixed_ts)

        c_fwd = list(claude_src.setting_items(self.root / "set_ord_fwd/.claude/settings.json", self.root / "set_ord_fwd", Counter()))
        c_rev = list(claude_src.setting_items(self.root / "set_ord_rev/.claude/settings.json", self.root / "set_ord_rev", Counter()))
        self.assertEqual(c_fwd, c_rev)

        x_fwd = list(codex_src.read(self.root / "set_ord_fwd", "personal", full=False))
        x_rev = list(codex_src.read(self.root / "set_ord_rev", "personal", full=False))
        self.assertEqual(x_fwd, x_rev)


if __name__ == "__main__":
    unittest.main()
