"""TEST-WALLCLOCK-GUARD-01: no test may assert a wall-clock bound, or read process-wide tracemalloc numbers, without the helper.

A raw `self.assertLess(time.monotonic() - t0, 2.5)` breaks under PYTHONTRACEMALLOC (every allocation is ~10x slower) and on a loaded CI box. tests/_timing.py's
assert_within skips only the bound. This test walks every tests/*.py with ast and fails, naming file:line, on:
  1. an ordering assertion (assertLess/LessEqual/Greater/GreaterEqual/AlmostEqual, or assertTrue/assertFalse/assert with a < <= > >= comparison) whose arguments
     contain a time call (time.time / monotonic / perf_counter / process_time, through any `import time as x` or `from time import ...`) or a name computed from one
     (t0, took, dt_reply, deadline ...). Waiting loops (`while time.time() < deadline`) are not assertions and are fine.
  2. a function that reads tracemalloc.get_traced_memory() without tracemalloc.reset_peak() (the peak is process-wide: it holds every earlier test's high-water mark).
ALLOW is empty on purpose; add an entry only with a reason."""
import ast
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
TIME_FUNCS = {"time", "monotonic", "perf_counter", "process_time", "time_ns", "monotonic_ns", "perf_counter_ns"}
ORDER_ASSERTS = {"assertLess", "assertLessEqual", "assertGreater", "assertGreaterEqual", "assertAlmostEqual", "assertNotAlmostEqual"}
BOOL_ASSERTS = {"assertTrue", "assertFalse"}
ORDER_OPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
ALLOW = {}     # {"file.py:function": "reason"}
SKIP_FILES = {"_timing.py", "test_wallclock_lint.py"}


def _time_names(tree):
    modules, funcs = set(), set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            modules |= {a.asname or a.name for a in n.names if a.name == "time"}
        elif isinstance(n, ast.ImportFrom) and n.module == "time":
            funcs |= {a.asname or a.name for a in n.names if a.name in TIME_FUNCS}
    return modules, funcs


def _is_time_call(n, modules, funcs):
    if not isinstance(n, ast.Call):
        return False
    f = n.func
    if isinstance(f, ast.Attribute):
        return isinstance(f.value, ast.Name) and f.value.id in modules and f.attr in TIME_FUNCS
    return isinstance(f, ast.Name) and f.id in funcs


def _tainted(scope, modules, funcs):
    """Names assigned (directly or through other tainted names) from a time call, in this function."""
    assigns = []
    for n in ast.walk(scope):
        if isinstance(n, ast.Assign):
            assigns.append(([t for t in n.targets], n.value))
        elif isinstance(n, (ast.AugAssign, ast.AnnAssign)) and n.value is not None:
            assigns.append(([n.target], n.value))
        elif isinstance(n, ast.NamedExpr):
            assigns.append(([n.target], n.value))
    names = set()
    changed = True
    while changed:
        changed = False
        for targets, value in assigns:
            hit = any(_is_time_call(x, modules, funcs) or (isinstance(x, ast.Name) and x.id in names) for x in ast.walk(value))
            if hit:
                for t in targets:
                    for x in ast.walk(t):
                        if isinstance(x, ast.Name) and x.id not in names:
                            names.add(x.id)
                            changed = True
    return names


def _touches_time(node, names, modules, funcs):
    return any(_is_time_call(x, modules, funcs) or (isinstance(x, ast.Name) and x.id in names) for x in ast.walk(node))


def lint_source(src, filename="<test>"):
    """['file:line: message', ...] for one module's source."""
    tree = ast.parse(src, filename=filename)
    modules, funcs = _time_names(tree)
    out = []
    scopes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))] + [tree]
    seen = set()
    for scope in scopes:
        names = _tainted(scope, modules, funcs)
        label = f"{Path(filename).name}:{getattr(scope, 'name', '<module>')}"
        if label in ALLOW:
            continue
        for n in ast.walk(scope):
            bad = None
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                a = n.func.attr
                if a in ORDER_ASSERTS and _touches_time(n, names, modules, funcs):
                    bad = a
                elif a in BOOL_ASSERTS and any(isinstance(c, ast.Compare) and any(isinstance(o, ORDER_OPS) for o in c.ops)
                                               and _touches_time(c, names, modules, funcs) for c in ast.walk(n)):
                    bad = a
            elif isinstance(n, ast.Assert) and any(isinstance(c, ast.Compare) and any(isinstance(o, ORDER_OPS) for o in c.ops)
                                                   and _touches_time(c, names, modules, funcs) for c in ast.walk(n.test)):
                bad = "assert"
            if bad and (n.lineno, bad) not in seen:
                seen.add((n.lineno, bad))
                out.append(f"{Path(filename).name}:{n.lineno}: raw wall-clock bound in {bad}(); use _timing.assert_within")
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            calls = {(x.func.attr if isinstance(x.func, ast.Attribute) else getattr(x.func, "id", "")) for x in ast.walk(scope) if isinstance(x, ast.Call)}
            if "get_traced_memory" in calls and "reset_peak" not in calls and label not in ALLOW:
                out.append(f"{Path(filename).name}:{scope.lineno}: {scope.name}() reads tracemalloc.get_traced_memory() without reset_peak(): the peak is process-wide")
    return sorted(set(out))


def lint_all():
    found = []
    for p in sorted(TESTS.glob("*.py")):
        if p.name not in SKIP_FILES:
            found += lint_source(p.read_text(encoding="utf-8"), p.name)
    return found


class WallClockLint(unittest.TestCase):
    def test_no_test_asserts_a_raw_wall_clock_bound_or_a_process_wide_tracemalloc_peak(self):
        self.assertEqual(lint_all(), [], "use tests/_timing.assert_within (skips only the bound under tracemalloc), or reset_peak() before measuring")

    def test_the_lint_sees_the_shapes_it_is_for(self):
        bad = [
            "import time\nclass T:\n def test(s):\n  t0 = time.monotonic()\n  s.assertLess(time.monotonic() - t0, 1)\n",
            "import time as _t\nclass T:\n def test(s):\n  t0 = _t.monotonic()\n  took = _t.monotonic() - t0\n  s.assertLess(took, 2.5)\n",
            "from time import perf_counter as pc\nclass T:\n def test(s):\n  a = pc()\n  dt = pc() - a\n  s.assertTrue(dt < 1.0)\n",
            "import time\ndef f():\n  t = time.time()\n  assert time.time() - t <= 5\n",
            "import time\nclass T:\n def test(s):\n  t0 = time.monotonic()\n  s.assertGreater(1, (time.monotonic() - t0) * 2)\n",
            "import tracemalloc\nclass T:\n def test(s):\n  tracemalloc.start()\n  _, peak = tracemalloc.get_traced_memory()\n  s.assertLess(peak, 5)\n",
        ]
        for src in bad:
            with self.subTest(src=src):
                self.assertTrue(lint_source(src, "x.py"), src)
        self.assertIn("x.py:5:", lint_source(bad[0], "x.py")[0])

    def test_the_lint_leaves_the_allowed_shapes_alone(self):
        good = [
            "import time\nfrom _timing import assert_within\nclass T:\n def test(s):\n  t0 = time.monotonic()\n  assert_within(s, 1, time.monotonic() - t0)\n",
            "import time\nclass T:\n def test(s):\n  deadline = time.time() + 5\n  while time.time() < deadline:\n   pass\n  s.assertTrue(True)\n",
            "import time\nclass T:\n def test(s):\n  s.assertEqual({'at': time.time()}['at'] > 0, True)\n  s.assertEqual(1, 1)\n",
            "import tracemalloc\nclass T:\n def test(s):\n  tracemalloc.reset_peak()\n  _, peak = tracemalloc.get_traced_memory()\n  s.assertLess(peak, 5)\n",
            "class T:\n def test(s):\n  s.assertLess(len('a'), 5)\n",
        ]
        for src in good:
            with self.subTest(src=src):
                self.assertEqual(lint_source(src, "x.py"), [], src)


class Helper(unittest.TestCase):
    def test_assert_within_checks_the_bound_and_skips_only_the_bound_while_tracing(self):
        import os
        from unittest import mock
        from _timing import assert_within, bound, factor
        import _timing
        with mock.patch.object(_timing.tracemalloc, "is_tracing", return_value=False):      # whatever the run is doing, test both branches
            assert_within(self, 1.0, 0.1)
            with self.assertRaises(AssertionError):
                assert_within(self, 1.0, 5.0)
        with mock.patch.object(_timing.tracemalloc, "is_tracing", return_value=True):
            assert_within(self, 1.0, 5.0)           # tracing: the bound is not asserted
        for env, want in (({}, 1.0), ({"OSS_TEST_TIME_FACTOR": "3"}, 3.0), ({"OSS_TEST_TIME_FACTOR": ""}, 1.0), ({"OSS_TEST_TIME_FACTOR": "x"}, 1.0),
                          ({"OSS_TEST_TIME_FACTOR": "0"}, 1.0), ({"OSS_TEST_TIME_FACTOR": "-2"}, 1.0)):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                if not env:
                    os.environ.pop("OSS_TEST_TIME_FACTOR", None)
                self.assertEqual(factor(), want)
                self.assertEqual(bound(2.0), 2.0 * want)


if __name__ == "__main__":
    unittest.main()
