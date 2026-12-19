"""GRM-18: `oss help wake`, `oss help identity`, and `oss wake` / `oss identity` (guessed commands) say what is true today.
Each factual claim in the help is pinned to the code it describes, so the text cannot drift from the behaviour."""
import contextlib, io, re, sys, unittest  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from oss import bridged, cli, helptext, launch  # noqa: E402


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def flat(s):
    return " ".join(s.split())


class WakeIdentityHelp(unittest.TestCase):
    def test_wake_states_the_three_facts(self):
        rc, out, _ = run("help", "wake")
        self.assertEqual(rc, 0)
        t = flat(out)
        self.assertIn("Daemon: yes", t)
        self.assertIn("it does not wake the laptop", t)
        self.assertIn("Nothing in OSS can wake a sleeping machine", t)
        self.assertIn("delivered only into a running agent session", t)
        self.assertIn("installs no launch agent or service", t)
        self.assertIn("never starts or restarts the daemon", t)

    def test_identity_states_how_identity_is_shared(self):
        rc, out, _ = run("help", "identity")
        self.assertEqual(rc, 0)
        t = flat(out)
        for want in ("Same name = same identity", "~/.oss/agents/NAME", "binding", "OSS_AGENT", "does not configure the Claude desktop app",
                     "that is not tested", "oss run claude --agent NAME", "agy has one identity per machine"):
            self.assertIn(want, t)

    def test_guessed_commands_print_the_topic_not_invalid_choice(self):
        for cmd in ("wake", "identity"):
            rc, out, err = run(cmd)
            self.assertEqual(rc, 0, cmd)
            self.assertEqual(err, "")
            self.assertEqual(out.rstrip("\n"), helptext.TOPICS[cmd].rstrip("\n"))
            self.assertNotIn("invalid choice", out + err)

    def test_the_guessed_commands_are_not_listed_as_real_commands(self):
        _, out, _ = run("--help")
        self.assertNotRegex(out, r"(?m)^\s{4}(wake|identity)\s")      # not in the command list
        self.assertNotIn("SUPPRESS", out)
        self.assertIn("oss help wake", out)
        self.assertIn("oss help identity", out)

    def test_unknown_topic_and_unknown_command_still_fail(self):
        rc, _, err = run("help", "sleep")
        self.assertEqual(rc, 2)
        self.assertIn("invalid choice", err)
        for want in ("wake", "identity", "messaging"):
            self.assertIn(want, err)
        rc, _, err = run("snooze")
        self.assertEqual(rc, 2)
        self.assertIn("unknown command 'snooze'", err)   # GRM-11 wording

    def test_topics_cross_reference_each_other_and_only_real_commands(self):
        commands = set()
        for cmd in re.findall(r"`oss ([a-z-]+)", helptext.WAKE + helptext.IDENTITY):
            commands.add(cmd)
        real = {"help", "join", "doctor", "status", "run", "leave", "update"}
        self.assertLessEqual(commands, real)
        for name in set(re.findall(r"\boss_[a-z_]+\b", helptext.WAKE + helptext.IDENTITY)):
            self.fail(f"unexpected tool name {name}")

    # ---- each claim is pinned to the code it describes ----
    def test_claim_daemon_not_answering_message_and_doctor_check_exist(self):
        src = (ROOT / "oss" / "cli.py").read_text()
        self.assertIn("the OSS daemon is not answering", src)
        self.assertIn('"daemon socket"', src)
        self.assertIn("wake target not up yet (start the session)", src)
        self.assertIn("I never restart it for you", src)

    def test_claim_no_launch_agent_or_service_is_installed_by_oss(self):
        for f in (ROOT / "oss").rglob("*.py"):
            if f.name in ("helptext.py", "uninstall.py"):   # uninstall.py only stops and removes OSS-named services
                continue
            text = f.read_text()
            self.assertNotRegex(text, r"(?i)launchctl|LaunchAgents|KeepAlive|systemctl|\.plist\b", f.name)

    def test_claim_daemon_is_outbound_only(self):
        self.assertIn("Nothing listens on TCP", flat(bridged.__doc__))
        self.assertIn("outbound-only", bridged.__doc__)

    def test_claim_offline_harness_is_held_and_retried_in_about_five_minutes(self):
        self.assertEqual(bridged.HOLD_S, 300)
        self.assertTrue(hasattr(bridged.Daemon if hasattr(bridged, "Daemon") else bridged, "release_held") or "release_held" in (ROOT / "oss" / "bridged.py").read_text())
        self.assertIn("5 minutes", helptext.WAKE)

    def test_claim_sleep_is_detected_as_a_clock_jump(self):
        self.assertIn('log("clock-jump")', (ROOT / "oss" / "bridged.py").read_text())

    def test_claim_identity_files_and_shim_inference(self):
        cli_src = (ROOT / "oss" / "cli.py").read_text()
        self.assertIn('adir / "agent.json"', cli_src)
        self.assertIn('token_file = adir / "token"', cli_src)
        self.assertIn('OSS_AGENT=a.agent', cli_src)
        self.assertTrue(callable(launch.infer_agent))
        self.assertIn("settings.local.json", (ROOT / "oss" / "harness" / "claude.py").read_text())
        self.assertIn("one identity per machine", (ROOT / "README.md").read_text())

    def test_claim_no_claude_desktop_harness_exists(self):
        self.assertFalse([n for n in cli.registry() if "desktop" in n.lower()], "a desktop harness now exists: update `oss help identity`")
        self.assertNotRegex(" ".join(sorted(cli.registry())), r"(?i)desktop")


if __name__ == "__main__":
    unittest.main()
