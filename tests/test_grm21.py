"""GRM-21 / GRM-73: -v, -V and --version are the same; reserved generic agent names are refused (exit 2)."""
import io, sys, unittest, contextlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import __version__, cli  # noqa: E402


def invoke(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 1
            if not isinstance(e.code, int) and e.code:
                err.write(str(e.code) + "\n")
    return rc, out.getvalue(), err.getvalue()


class Version(unittest.TestCase):
    def test_all_three_spellings_print_the_version_and_nothing_else(self):
        for flag in ("-v", "-V", "--version"):
            with self.subTest(flag=flag):
                self.assertEqual(invoke(flag), (0, f"oss {__version__}\n", ""))

    def test_unknown_top_level_flags_are_named(self):
        for flag in ("--bogus", "-x", "-vv", "--versoin"):
            with self.subTest(flag=flag):
                rc, _, err = invoke(flag)
                self.assertEqual(rc, 2)
                self.assertIn(flag, err)
                self.assertNotIn("required: cmd", err)

    def test_no_args_keeps_its_message(self):
        rc, _, err = invoke()
        self.assertEqual(rc, 2)
        self.assertIn("no command given", err)


class ReservedNames(unittest.TestCase):
    RESERVED = ("agent", "name", "my-agent", "test", "example", "Agent", "TEST", "<agent>", " Test ")

    def test_join_and_doctor_refuse_each_with_exit_2_and_a_suggestion(self):
        for n in self.RESERVED:
            for argv in (("join", "--harness", "claude", "--agent", n), ("doctor", "--agent", n),
                         ("run", "claude", "--agent", n)):
                with self.subTest(argv=argv):
                    rc, _, err = invoke(*argv)
                    self.assertEqual(rc, 2, err)
                    self.assertIn(repr(n), err)                  # the value is named
                    self.assertIn("reserved placeholder name", err)
                    self.assertIn("lane-7", err)                 # a specific example
                    self.assertNotIn("not joined", err)

    def test_valid_names_still_pass_the_check(self):
        for n in ("lane-7", "agent-1", "test-bot", "my-agent2", "review-bot", "testing"):
            with self.subTest(name=n):
                self.assertIsNone(cli.reject_placeholder_name(n))
        rc, _, err = invoke("doctor", "--agent", "lane-7")
        self.assertEqual(rc, 1)
        self.assertNotIn("reserved", err)


if __name__ == "__main__":
    unittest.main()
