"""TOOL-CI-04: the parallel CI runner names a version that exits nonzero, and keeps each version's HOME apart."""
import shutil
import subprocess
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


class CiMatrixOnCodeBuild(unittest.TestCase):
    """main's buildspec still calls tools/test.sh four times. CodeBuild coalesces that into one matrix."""

    def _run(self, build_id, cmd, hits, minor):
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(hits.parent),
            "TMPDIR": str(hits.parent),
            "CODEBUILD_BUILD_ID": build_id,
            "OSS_CI_MATRIX_CMD": cmd,
            "OSS_TEST_CMD": f"uv run --python {minor} python",
        }
        return subprocess.run(
            ["/bin/sh", str(ROOT / "tools" / "test.sh")],
            capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=30,
        )

    def test_four_sequential_commands_run_the_matrix_once(self):
        with tempfile.TemporaryDirectory() as t:
            hits = Path(t) / "hits"
            build_id = "unit-" + Path(t).name
            slot = Path("/tmp") / f"oss-ci-matrix.{build_id}"
            cmd = f'echo "$OSS_CI_PY" >> "{hits}"; echo "Ran 4 tests in 0.002s"'
            try:
                first = self._run(build_id, cmd, hits, "3.11")
                self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
                self.assertIn("python 3.11: Ran 4 tests in 0.002s, wall ", first.stdout)
                self.assertIn("python 3.14: Ran 4 tests in 0.002s, wall ", first.stdout)
                second = self._run(build_id, cmd, hits, "3.12")
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                self.assertNotIn("python 3.11:", second.stdout)
                lines = sorted(x for x in hits.read_text().splitlines() if x)
                self.assertEqual(lines, ["3.11", "3.12", "3.13", "3.14"])
            finally:
                shutil.rmtree(slot, ignore_errors=True)

    def test_a_nonzero_matrix_is_reused_by_the_later_commands(self):
        with tempfile.TemporaryDirectory() as t:
            hits = Path(t) / "hits"
            build_id = "unit-" + Path(t).name
            slot = Path("/tmp") / f"oss-ci-matrix.{build_id}"
            cmd = f'echo "$OSS_CI_PY" >> "{hits}"; echo "Ran 2 tests in 0.010s"; test "$OSS_CI_PY" != 3.12'
            try:
                first = self._run(build_id, cmd, hits, "3.11")
                blob = first.stdout + first.stderr
                self.assertNotEqual(first.returncode, 0, blob)
                self.assertIn("python 3.12: exit ", first.stdout)
                second = self._run(build_id, cmd, hits, "3.14")
                self.assertEqual(second.returncode, first.returncode)
                self.assertNotIn("python 3.12:", second.stdout)
                lines = sorted(x for x in hits.read_text().splitlines() if x)
                self.assertEqual(lines, ["3.11", "3.12", "3.13", "3.14"])
            finally:
                shutil.rmtree(slot, ignore_errors=True)

    def test_without_codebuild_the_uv_command_stays_a_single_run(self):
        with tempfile.TemporaryDirectory() as t:
            hits = Path(t) / "hits"
            env = {
                "PATH": "/usr/bin:/bin",
                "HOME": t,
                "TMPDIR": t,
                "OSS_CI_MATRIX_CMD": f'echo ran >> "{hits}"',
                "OSS_TEST_CMD": "uv run --python 3.11 python",
            }
            res = subprocess.run(
                ["/bin/sh", str(ROOT / "tools" / "test.sh")],
                capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=30,
            )
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse(hits.exists())


if __name__ == "__main__":
    unittest.main()
