"""GRM-16: `oss uninstall` (anchored, idempotent, confirmed) and `oss devices` (console pointer, exit 2)."""
import io, os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import cli, helptext, uninstall  # noqa: E402


def run(*argv, stdin_tty=False):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "stdin", mock.Mock(isatty=lambda: stdin_tty, readline=lambda: "n\n")), \
            mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
    return rc, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        r = Path(os.path.realpath(self.tmp.name))
        self.home, self.ossh = r / "home", r / "home" / ".oss"
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.home), "OSS_HOME": str(self.ossh)})
        self.env.start(); self.addCleanup(self.env.stop)
        stops = mock.patch.object(uninstall, "_svc_stop")   # never touch the real launchctl / systemctl
        self.stops = stops.start(); self.addCleanup(stops.stop)
        h = self.home
        self.ours = [self.ossh / "state.json", self.ossh / "agents", self.ossh / "versions" / "1" / "venv",
                     h / ".local/share/oss/venv/bin/oss",
                     h / "Library/LaunchAgents/com.opensubspace.bridged.plist", h / "Library/LaunchAgents/oss-bridge.plist",
                     h / "Library/LaunchAgents/oss.daemon.plist", h / "Library/LaunchAgents/dev.opensubspace.x.plist",
                     h / ".config/systemd/user/oss.service", h / ".config/systemd/user/oss-bridge.service"]
        self.others = [h / "Library/LaunchAgents/com.apple.glossary.plist", h / "Library/LaunchAgents/crossfit.plist",
                       h / "Library/LaunchAgents/boss.plist", h / ".config/systemd/user/glossary.service",
                       h / ".config/systemd/user/boss-oss.service", h / ".local/bin/other-tool", h / "Documents/notes.txt",
                       h / ".config/oss/keep.toml", h / ".local/share/ossify/x"]
        for p in self.ours + self.others:
            if p.name in ("agents", "venv"):
                p.mkdir(parents=True, exist_ok=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                if not p.exists():
                    p.write_text('{"current": "1", "previous": []}' if p.name == "state.json" else "x")
        shim = h / ".local/bin/oss"
        shim.symlink_to(h / ".local/share/oss/venv/bin/oss")
        self.shim = shim
        self.ours.append(shim)

    def snapshot(self, paths_):
        return {p: p.exists() or p.is_symlink() for p in paths_}


class Uninstall(Base):
    def test_dry_run_lists_exactly_the_anchored_set_and_changes_nothing(self):
        before = self.snapshot(self.ours + self.others)
        rc, out, err = run("uninstall", "--dry-run")
        self.assertEqual(rc, 0, err)
        for p in (self.ossh, self.home / ".local/share/oss", self.shim,
                  self.home / "Library/LaunchAgents/com.opensubspace.bridged.plist", self.home / "Library/LaunchAgents/oss-bridge.plist",
                  self.home / "Library/LaunchAgents/oss.daemon.plist", self.home / "Library/LaunchAgents/dev.opensubspace.x.plist",
                  self.home / ".config/systemd/user/oss.service", self.home / ".config/systemd/user/oss-bridge.service"):
            self.assertIn(f"would remove {p}", out)
        for p in self.others:
            self.assertNotIn(str(p), out)
        self.assertNotIn(str(self.home / ".config/oss"), out)   # only with --purge
        self.assertEqual(before, self.snapshot(self.ours + self.others))
        self.stops.assert_not_called()

    def test_real_uninstall_removes_exactly_the_set_and_is_idempotent(self):
        rc, out, err = run("uninstall", "--yes")
        self.assertEqual(rc, 0, err)
        self.assertTrue(all(not v for v in self.snapshot(self.ours).values()), self.snapshot(self.ours))
        self.assertFalse(self.ossh.exists())
        self.assertTrue(all(v for v in self.snapshot(self.others).values()), self.snapshot(self.others))
        self.assertTrue((self.home / "Library/LaunchAgents").is_dir() and (self.home / ".local/bin").is_dir())
        self.assertTrue(any(k == "launchagent" for k, _ in (c.args for c in self.stops.call_args_list)))
        rc2, out2, err2 = run("uninstall", "--yes")
        self.assertEqual((rc2, err2), (0, ""))
        self.assertIn("nothing to remove", out2)
        self.assertTrue(all(v for v in self.snapshot(self.others).values()))

    def test_purge_adds_config_dir_only_then(self):
        run("uninstall", "--yes")
        self.assertTrue((self.home / ".config/oss/keep.toml").exists())
        rc, _, err = run("uninstall", "--yes", "--purge")
        self.assertEqual(rc, 0, err)
        self.assertFalse((self.home / ".config/oss").exists())

    def test_confirmation_is_required_without_yes(self):
        rc, _, err = run("uninstall")           # no terminal
        self.assertEqual(rc, 2)
        self.assertIn("--yes", err)
        self.assertTrue(self.ossh.exists())
        with mock.patch("builtins.input", return_value="n"):
            rc, out, _ = run("uninstall", stdin_tty=True)
        self.assertEqual(rc, 1)
        self.assertIn("cancelled", out)
        self.assertTrue(self.ossh.exists())
        with mock.patch("builtins.input", return_value="y"):
            rc, _, err = run("uninstall", stdin_tty=True)
        self.assertEqual(rc, 0, err)
        self.assertFalse(self.ossh.exists())

    def test_foreign_shim_symlink_and_symlinked_dirs_are_left_alone(self):
        self.shim.unlink()
        elsewhere = self.home / "elsewhere-tool"
        elsewhere.write_text("x")
        self.shim.symlink_to(elsewhere)
        victim = self.home / "victim"; victim.mkdir(); (victim / "f").write_text("x")
        plist = self.home / "Library/LaunchAgents/oss-link.plist"
        plist.symlink_to(victim / "f")
        run("uninstall", "--yes")
        self.assertTrue(self.shim.is_symlink() and elsewhere.exists())
        self.assertTrue(plist.is_symlink() and (victim / "f").exists())

    def test_oss_home_that_is_home_or_not_oss_state_is_refused(self):
        for bad in (self.home, self.home / "Documents"):
            with mock.patch.dict(os.environ, {"OSS_HOME": str(bad)}):
                rc, out, _ = run("uninstall", "--dry-run")
            self.assertNotIn(f"would remove {bad}\n", out + "\n")
        self.assertTrue((self.home / "Documents/notes.txt").exists())

    def test_agents_are_unbound_first_and_failures_do_not_block(self):
        for n in ("a1", "a2"):
            (self.ossh / "agents" / n).mkdir(parents=True)
            (self.ossh / "agents" / n / "agent.json").write_text("{}")
        rc, out, _ = run("uninstall", "--dry-run")
        self.assertIn("would unbind 2 agent(s)", out)
        self.assertIn("a1, a2", out)
        called = []
        with mock.patch.object(cli, "cmd_leave", side_effect=lambda ns: called.append(ns.agent) or (_ for _ in ()).throw(SystemExit(1))):
            rc, _, err = run("uninstall", "--yes")
        self.assertEqual((rc, called), (0, ["a1", "a2"]))
        self.assertIn("could not unbind a1", err)
        self.assertFalse(self.ossh.exists())
        (self.ossh / "agents" / "a1").mkdir(parents=True, exist_ok=True)

    def test_keep_agents_skips_unbinding(self):
        (self.ossh / "agents" / "a1").mkdir(parents=True)
        (self.ossh / "agents" / "a1" / "agent.json").write_text("{}")
        with mock.patch.object(cli, "cmd_leave") as leave:
            run("uninstall", "--yes", "--keep-agents")
        leave.assert_not_called()


class Devices(Base):
    def test_devices_points_at_the_console_and_exits_2(self):
        for argv in (("devices",), ("devices", "list"), ("devices", "retire", "dev_1"), ("devices", "retire", "dev_1", "--self", "--yes")):
            rc, out, err = run(*argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn(uninstall.CONSOLE_URL, err)
            self.assertIn("Pending device sign-ins", err)
            self.assertEqual(out, "")


class HelpText(unittest.TestCase):
    def test_top_level_help_names_both_commands(self):
        rc, out, _ = run("--help")
        self.assertEqual(rc, 0)
        self.assertIn("uninstall [--dry-run] [--yes]", out)
        self.assertIn("devices [retire ID] [--self]", out)
        self.assertIn("remove the oss client from this machine", out)
        self.assertIn("devices on your account", out)

    def test_command_help(self):
        _, out, _ = run("uninstall", "--help")
        for w in ("--dry-run", "--yes", "--keep-agents", "--purge", "exits 0", "~/.oss"):
            self.assertIn(w, out)
        _, out, _ = run("devices", "--help")
        for w in ("--self", "console", "exits 2"):
            self.assertIn(w, out)


if __name__ == "__main__":
    unittest.main()


class OssHomeMarker(unittest.TestCase):
    """An OSS_HOME that points at an ordinary directory is never removed, whatever generic names it holds."""

    def test_a_generic_directory_with_bin_and_config_json_is_refused(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(os.path.realpath(t)) / "home"
            proj = home / "Projects"
            for d in ("bin", "versions", "agents"):
                (proj / d).mkdir(parents=True)
            (proj / "config.json").write_text("{}")
            (proj / "state.json").write_text('{"name": "my-app"}')
            (proj / "bin" / "build.sh").write_text("x")
            with mock.patch.dict(os.environ, {"HOME": str(home), "OSS_HOME": str(proj)}):
                self.assertFalse(uninstall._oss_home_ok(proj))
                self.assertNotIn(("tree", proj), uninstall.plan())

    def test_each_file_oss_writes_is_enough(self):
        with tempfile.TemporaryDirectory() as t:
            home = Path(os.path.realpath(t)) / "home"
            cases = {"shim": lambda h: (h / "bin").mkdir(parents=True) or (h / "bin" / "oss-shim").write_text("x"),
                     "agent": lambda h: (h / "agents" / "a").mkdir(parents=True) or (h / "agents" / "a" / "agent.json").write_text("{}"),
                     "state": lambda h: h.mkdir(parents=True) or (h / "state.json").write_text('{"current": null, "previous": []}'),
                     "config": lambda h: h.mkdir(parents=True) or (h / "config.json").write_text('{"daemon_config": "/x"}')}
            for name, make in cases.items():
                h = home / f".oss-{name}"
                make(h)
                with mock.patch.dict(os.environ, {"HOME": str(home), "OSS_HOME": str(h)}):
                    self.assertTrue(uninstall._oss_home_ok(h), name)

