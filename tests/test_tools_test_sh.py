"""QA-ENV-01: tools/test.sh is the one documented way to run the suite. Offline checks of its guard rails (no venv is built here)."""
import os
import subprocess, re, stat, subprocess, sys, tempfile, unittest  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "test.sh"


def run(path_dirs, *args):
    env = {"PATH": os.pathsep.join(path_dirs) + os.pathsep + "/usr/bin:/bin", "HOME": tempfile.gettempdir()}
    return subprocess.run(["/bin/sh", str(SCRIPT), *args], capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=60)


class ToolsTestSh(unittest.TestCase):
    def fake_bin(self, **scripts):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for name, body in scripts.items():
            f = Path(d.name) / name
            f.write_text("#!/bin/sh\n" + body + "\n")
            f.chmod(0o755)
        return d.name

    def test_script_is_executable_posix_sh_and_fails_on_error(self):
        # CI source bundles (CodeBuild) can drop the exec bit, so check the mode git records, not the checkout's.
        ls = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--stage", "tools/test.sh"], capture_output=True, text=True)
        if ls.returncode == 0 and ls.stdout.strip():
            self.assertTrue(ls.stdout.startswith("100755 "), f"tools/test.sh must be committed executable: {ls.stdout.strip()}")
        text = SCRIPT.read_text()
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertRegex(text, r"(?m)^set -eu$")
        self.assertIn('-W error::ResourceWarning -m unittest discover -s tests "$@"', text)   # MCP-CLOSE-01: leaks fail; extra args pass through
        self.assertIn("grep -q 'ResourceWarning'", text)            # a warning raised in a finalizer is "Exception ignored", so the output is scanned
        self.assertIn('exit "$rc"', text)                            # the exit status is still unittest's (or 1 for a leak)
        self.assertNotRegex(text, r"\[\[|\bfunction\b|==|<<<")                                # no bashisms

    def test_it_matches_what_ci_runs(self):
        ci = (ROOT / "ci" / "buildspec-ci.yml").read_text()
        self.assertIn("python -m unittest discover -s tests", ci)
        want = re.search(r"--python (\d+\.\d+)", ci).group(1)
        self.assertIn(f"OSS_TEST_PYTHON:-{want}", SCRIPT.read_text(), "tools/test.sh must default to the Python minor CI uses")

    def test_it_never_writes_user_config(self):
        text = SCRIPT.read_text()
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        self.assertIn("PIP_CONFIG_FILE=/dev/null", code)
        self.assertNotRegex(code, r"\$HOME|~/|\.config|\.bashrc|\.zshrc|pip config")

    def test_an_old_python_is_refused_before_anything_is_installed(self):
        old = self.fake_bin(python3='[ "$1" = "-c" ] && exit 1\nexit 0')
        res = run([old])
        self.assertEqual(res.returncode, 2)
        self.assertIn("older than 3.11", res.stderr)

    def test_venv_is_ignored_by_git(self):
        self.assertIn(".venv/", (ROOT / ".gitignore").read_text().split())

    def test_readme_documents_it(self):
        readme = (ROOT / "README.md").read_text()
        self.assertIn("tools/test.sh", readme)
        self.assertIn("one way to run the tests", readme)


if __name__ == "__main__":
    unittest.main()
