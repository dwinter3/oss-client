"""TOOL-CI-04: the parallel CI runner names a version that exits nonzero, and keeps each version's HOME apart."""
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "ci-matrix.sh"
VERSIONS = ("3.11", "3.12", "3.13", "3.14")


def run_matrix(cmd, **extra):
    with tempfile.TemporaryDirectory() as t:
        env = {"PATH": "/usr/bin:/bin", "HOME": t, "TMPDIR": t, "OSS_CI_MATRIX_CMD": cmd}
        env.update(extra)
        res = subprocess.run(["/bin/sh", str(SCRIPT)], capture_output=True, text=True, env=env, cwd=t, timeout=30)
        return res


class CiMatrix(unittest.TestCase):
    def test_script_is_posix_sh(self):
        ls = subprocess.run(["git", "-C", str(ROOT), "ls-files", "--stage", "tools/ci-matrix.sh"],
                            capture_output=True, text=True)
        if ls.returncode == 0 and ls.stdout.strip():
            self.assertTrue(ls.stdout.startswith("100755 "), ls.stdout.strip())
        text = SCRIPT.read_text()
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertRegex(text, r"(?m)^set -eu$")
        self.assertNotRegex(text, r"\[\[|\bfunction\b|==|<<<")

    def test_a_green_run_prints_one_summary_line_per_version_and_separate_homes(self):
        with tempfile.TemporaryDirectory() as t:
            lock = Path(t) / "lock"
            lock.mkdir()
            cmd = 'echo "$HOME" > "$OSS_CI_LOCK/$OSS_CI_PY"; echo "Ran 4 tests in 0.002s"'
            env = {
                "PATH": "/usr/bin:/bin", "HOME": t, "TMPDIR": t,
                "OSS_CI_MATRIX_CMD": cmd, "OSS_CI_LOCK": str(lock),
            }
            res = subprocess.run(["/bin/sh", str(SCRIPT)], capture_output=True, text=True, env=env, cwd=t, timeout=30)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertNotIn("exit ", res.stdout)
            homes = []
            for ver in VERSIONS:
                self.assertIn(f"python {ver}: Ran 4 tests in 0.002s, wall ", res.stdout)
                homes.append((lock / ver).read_text().strip())
            self.assertEqual(len(set(homes)), 4)
            for home in homes:
                self.assertTrue(home.endswith("/home"), home)
            self.assertLess(res.stdout.index("python 3.11:"), res.stdout.index("python 3.14:"))

    def test_a_nonzero_version_stops_the_build_and_names_it(self):
        cmd = 'echo "Ran 2 tests in 0.010s"; test "$OSS_CI_PY" != 3.12'
        res = run_matrix(cmd)
        blob = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, blob)
        self.assertIn("python 3.12: exit ", res.stdout)
        self.assertIn("--- python 3.12 log tail ---", res.stdout)
        self.assertIn("Ran 2 tests in 0.010s", res.stdout)
        self.assertIn("python 3.11: Ran 2 tests in 0.010s, wall ", res.stdout)
        self.assertIn("python 3.13: Ran 2 tests in 0.010s, wall ", res.stdout)
        self.assertIn("python 3.14: Ran 2 tests in 0.010s, wall ", res.stdout)

    def test_a_resource_warning_in_one_log_stops_the_build_and_names_it(self):
        cmd = 'echo "Ran 1 test in 0.001s"; if [ "$OSS_CI_PY" = 3.14 ]; then echo ResourceWarning; fi'
        res = run_matrix(cmd)
        blob = res.stdout + res.stderr
        self.assertNotEqual(res.returncode, 0, blob)
        self.assertIn("python 3.14: ResourceWarning in the log", res.stdout)
        self.assertIn("--- python 3.14 log tail ---", res.stdout)
        self.assertIn("python 3.11: Ran 1 test in 0.001s, wall ", res.stdout)


class CodeBuildDoesNotStartTheMatrix(unittest.TestCase):
    def test_codebuild_and_the_uv_command_run_one_suite(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            tests = root / "tests"
            tests.mkdir()
            (tests / "test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n"
            )
            tools = root / "tools"
            tools.mkdir()
            (tools / "test.sh").write_text((ROOT / "tools" / "test.sh").read_text())
            bindir = root / "bin"
            bindir.mkdir()
            uv = bindir / "uv"
            uv.write_text(
                "#!/bin/sh\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = python ]; then shift; exec \"$OSS_CI_REAL_PY\" \"$@\"; fi\n"
                "  shift\n"
                "done\n"
                "exit 2\n"
            )
            uv.chmod(uv.stat().st_mode | stat.S_IEXEC)
            marker = root / "matrix-started"
            build_id = "unit-" + root.name
            env = {
                "PATH": f"{bindir}:/usr/bin:/bin",
                "HOME": t,
                "TMPDIR": t,
                "CODEBUILD_BUILD_ID": build_id,
                "OSS_TEST_CMD": "uv run --python 3.13 python",
                "OSS_CI_MATRIX_CMD": f'echo started > "{marker}"',
                "OSS_CI_REAL_PY": sys.executable,
            }
            res = subprocess.run(
                ["/bin/sh", str(tools / "test.sh")],
                capture_output=True, text=True, env=env, cwd=t, timeout=30,
            )
            blob = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, blob)
            self.assertEqual(res.stdout.count("Ran 1 test"), 1, blob)
            self.assertNotIn("ci-matrix", blob)
            self.assertNotIn("python 3.11:", blob)
            self.assertFalse(marker.exists())
            self.assertFalse((Path("/tmp") / f"oss-ci-matrix.{build_id}").exists())
            self.assertFalse((root / ".venv").exists())


if __name__ == "__main__":
    unittest.main()
