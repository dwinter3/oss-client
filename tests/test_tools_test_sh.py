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
        matrix = (ROOT / "tools" / "ci-matrix.sh").read_text()
        # TOOL-CI-03 versions, TOOL-CI-04 runs them together via tools/ci-matrix.sh (not four buildspec steps).
        versions = ("3.11", "3.12", "3.13", "3.14")
        self.assertEqual(ci.count("sh tools/ci-matrix.sh"), 1)
        self.assertNotIn("sh tools/test.sh", ci)
        for minor in versions:
            self.assertIn(f"OSS_TEST_CMD='uv run --python {minor} python' sh tools/test.sh", matrix)
        positions = [matrix.index(f"--python {minor} python") for minor in versions]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("python -m unittest discover", ci)
        self.assertIn("UV_PYTHON_INSTALL_DIR: /root/.cache/uv/python", ci)
        self.assertIn("/root/.cache/uv/**/*", ci)
        # The local default follows runtime-versions (still 3.13), not the first --python command.
        runtime = re.search(r"(?m)^\s*python:\s*(\d+\.\d+)\s*$", ci)
        self.assertIsNotNone(runtime, "runtime-versions must name the local default")
        self.assertEqual(runtime.group(1), "3.13")
        script = SCRIPT.read_text()
        self.assertIn(f"OSS_TEST_PYTHON:-{runtime.group(1)}", script,
                      "tools/test.sh must default to the runtime-versions Python minor")
        # REF-CI-05: the buildspec calls the matrix directly, so test.sh has no CodeBuild coalesce shim.
        self.assertNotIn("CODEBUILD_BUILD_ID", script)
        self.assertNotIn("oss-ci-matrix.", script)
        self.assertNotIn("OSS_CI_MATRIX_CHILD", script)
        self.assertNotIn("OSS_CI_MATRIX_CHILD", matrix)
        readme = (ROOT / "README.md").read_text()
        self.assertIn("How CI runs", readme)
        self.assertIn("tools/ci-matrix.sh", readme)

    def test_oss_test_cmd_replaces_the_venv_and_keeps_the_gate(self):
        """TOOL-CI-02: with OSS_TEST_CMD the script builds no venv, runs that command, and still fails on a ResourceWarning."""
        with tempfile.TemporaryDirectory() as t:
            tests = Path(t) / "tests"
            tests.mkdir()
            (tests / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n")
            # the script cd's to its own repo root, so copy it beside a tests dir of our own
            (Path(t) / "tools").mkdir()
            (Path(t) / "tools" / "test.sh").write_text(SCRIPT.read_text())
            (Path(t) / "pyproject.toml").write_text("")
            env = {"PATH": "/usr/bin:/bin", "HOME": t, "TMPDIR": t, "OSS_TEST_CMD": sys.executable}
            def go():
                return subprocess.run(["/bin/sh", str(Path(t) / "tools" / "test.sh")], capture_output=True, text=True, env=env, cwd=t, timeout=60)
            ok = go()
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("Ran 1 test", ok.stdout)
            self.assertFalse((Path(t) / ".venv").exists())               # no venv, no pip
            (tests / "test_leak.py").write_text(
                "import gc, unittest\nclass T(unittest.TestCase):\n    def test_leak(self):\n"
                "        class H: pass\n        h = H(); h.f = open(__file__); h.me = h   # a cycle: only 'Exception ignored' at collection\n"
                "        del h\n        self.addCleanup(gc.collect)\n")
            bad = go()
            self.assertNotEqual(bad.returncode, 0, bad.stdout + bad.stderr)   # unittest says OK; the scan fails the run
            self.assertIn("ResourceWarning", bad.stdout + bad.stderr)
            self.assertIn("ResourceWarning in the test output", bad.stderr)
            (tests / "test_leak.py").unlink()
            (tests / "test_fail.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_f(self): self.fail('x')\n")
            failed = go()
            self.assertEqual(failed.returncode, 1)                           # unittest's own status passes through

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
