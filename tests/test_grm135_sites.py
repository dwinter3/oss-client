"""TEST-GRM135-SITES-01: each error/output site GRM-135 made home-relative has its own test. HOME is a temp dir; the output must show ~/... and no
absolute home, temp root or /private prefix. Fakes only: the daemon `ask`, the harness version probe, the spec check and the store are patched;
no Keychain, no `security`, no network, no hub, no real daemon, no subprocess."""
import argparse, contextlib, io, json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss import cli  # noqa: E402
from test_grm03 import Fresh  # noqa: E402


class Sites(Fresh):
    def setUp(self):
        super().setUp()
        for t in (mock.patch("socket.socket.connect", side_effect=AssertionError("network")), mock.patch("subprocess.run", side_effect=AssertionError("ran a program")),
                  mock.patch("subprocess.Popen", side_effect=AssertionError("ran a program"))):
            t.start()
            self.addCleanup(t.stop)

    def no_abs(self, text):
        for root in (str(self.home), str(self.root), os.path.realpath(self.root), "/private/", "/Users/", "/var/folders"):
            self.assertNotIn(root, text)

    def capture(self, fn, *a, **k):
        out, err = io.StringIO(), io.StringIO()
        exc = None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                fn(*a, **k)
            except SystemExit as e:
                exc = e
        return out.getvalue() + err.getvalue() + (str(exc) if exc is not None else ""), exc

    def cfg(self, **extra):
        p = self.home / "bridged.json"
        p.write_text(json.dumps({"agents": {}, **extra}))
        return p

    def real_join(self, *extra, ask=None, check_spec=None):
        patches = [mock.patch.object(cli, "version_of", return_value=("/fake/claude", "2.1.300")), mock.patch.object(cli, "ask", return_value=ask),
                   mock.patch.object(cli.dropins, "recorded_binary", return_value=None)]
        if check_spec is not None:
            patches.append(mock.patch.object(cli.bridged, "check_spec", return_value=check_spec))
        with contextlib.ExitStack() as st:
            for p in patches:
                st.enter_context(p)
            return self.run_cli("join", "--harness", "claude", "--agent", "sunny", "--daemon-config", str(self.cfg(socket=str(self.home / "run" / "bridge.sock"))), *extra)

    # 1. the socket
    def test_daemon_not_answering_names_the_socket_home_relative(self):
        rc, out, err = self.real_join(ask=None)
        text = out + err
        self.assertIn("the OSS daemon is not answering on ~/run/bridge.sock", text)
        self.no_abs(text)

    # 2. the refused binary
    def test_refusing_to_join_names_the_binary_home_relative(self):
        rc, out, err = self.real_join(ask={"ok": True}, check_spec=("binary", str(self.home / "bin" / "claude")))
        text = out + err
        self.assertEqual(rc, 1)
        self.assertIn("refusing to join sunny: ~/bin/claude is not an acceptable path (binary)", text)
        self.no_abs(text)

    # 3. the log-sharing line
    def test_log_sharing_line_names_the_config_home_relative(self):
        cfg = self.cfg()
        text, _ = self.capture(cli.ask_share_logs, argparse.Namespace(share_logs="yes"), cfg, {})
        self.assertIn("(ship_logs in ~/bridged.json)", text)
        self.no_abs(text)

    # 4. the status workspace column
    def test_status_workspace_column_is_home_relative(self):
        d = self.home / ".oss" / "agents" / "sunny"
        d.mkdir(parents=True)
        (d / "agent.json").write_text(json.dumps({"name": "sunny", "harness": "claude", "scope": "project", "workspace": str(self.home / "proj" / "ws")}))
        with mock.patch.object(cli, "ask", return_value=None):
            rc, out, err = self.run_cli("status")
        self.assertEqual(rc, 0)
        self.assertIn("sunny\tclaude\tproject\t~/proj/ws", out)
        self.no_abs(out + err)

    # 5. the push default input dir
    def test_push_default_input_dir_is_home_relative(self):
        fake = {"pushed": 0, "already_stored": 0, "scanned": 0, "skipped_invalid": 0, "refused_plaintext": 0, "failed": []}
        a = argparse.Namespace(indir=None, from_scope="personal", scope="team_x", daemon_config=None)
        with mock.patch.object(cli, "store_client", return_value=(object(), "t")), mock.patch("oss.sync.store.push", return_value=fake):
            text, _ = self.capture(cli.cmd_push, a)
        self.assertIn("in ~/.oss/context ->", text)
        self.no_abs(text)

    # 6. the hydrate output file
    def test_hydrate_output_file_is_home_relative(self):
        ws = self.home / "proj"
        ws.mkdir()
        indir = self.home / "cap" / "personal" / "codex" / "memory.fact" / "2025"
        indir.mkdir(parents=True)
        (indir / "a.json.enc").write_text("{}")
        rc, out, err = self.run_cli("hydrate", "--harness", "claude", "--in", str(self.home / "cap"), "--workspace", str(ws))
        self.assertEqual(rc, 0, out + err)
        self.assertIn("-> ~/proj/CLAUDE.md:", out)
        self.no_abs(out)


if __name__ == "__main__":
    unittest.main()
