"""Regression table for gremlins fixed on main; every row uses the real CLI."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_cli import Env  # noqa: E402


ROWS = [
    ("GRM-21", 0, (("-v",),), "oss "),
    ("GRM-61", 0, (("-v",),), "oss "),
    ("GRM-58", 0, (("status", "--json"),), '"agents": []'),
    ("GRM-67", 0, (("status", "--compact"),), "No agents joined on this machine. Next: oss join --harness HARNESS --agent NAME"),
    ("GRM-72", 1, (("doctor", "--json"),), '"agents": []'),
    ("GRM-59", 2, (("doctor", "--bogus"),), "usage: oss doctor"),
    ("GRM-69", 2, (("status", "--bogus"),), "usage: oss status"),
    ("GRM-60", 0, (("join", "--harness", "kimi", "--agent", "bob", "--dry-run"),), "no daemon config yet"),
    ("GRM-68", 0, (("join", "--harness", "kimi", "--agent", "bob", "--dry-run"),), "no daemon config yet"),
    ("GRM-62", 2, ((),), "no command given"),
    ("GRM-63", 2, (
        ("join", "--harness", "kimi", "--agent", "your-agent", "--dry-run"),
        ("join", "--harness", "kimi", "--agent", "my-agent", "--dry-run"),
    ), "placeholder"),
    ("GRM-64", 2, (("stauts",),), "Did you mean 'status'"),
    ("GRM-65", 0, (("status",),), "No agents joined on this machine. Next: oss join --harness HARNESS --agent NAME"),
    ("GRM-70", 0, (("help",),), "OpenSubspace"),
]


class GremlinRegressionTable(Env):
    def setUp(self):
        super().setUp()
        home = self.root / "home"
        home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(home)})
        env.start()
        self.addCleanup(env.stop)

    def test_fixed_gremlins(self):
        self.assertEqual(len(ROWS), 14)
        self.assertEqual(len({row[0] for row in ROWS}), len(ROWS))
        for grm, code, commands, needle in ROWS:
            for argv in commands:
                with self.subTest(grm=grm, argv=argv):
                    rc, out, err = self.run_cli(*argv)
                    blob = out + err
                    self.assertEqual(rc, code, blob)
                    self.assertIn(needle, blob)
                    if grm in {"GRM-58", "GRM-72"}:
                        self.assertIsInstance(json.loads(out), dict)
                    if grm in {"GRM-60", "GRM-68"}:
                        self.assertNotIn("invalid choice", blob)


if __name__ == "__main__":
    unittest.main()
