"""TEST-WALLCLOCK-GUARD-01: the one way a test may assert a wall-clock bound.

A bound like "this took under 2.5 s" means nothing while tracemalloc is tracing (every allocation is about 10x slower; PYTHONTRACEMALLOC=25 is how leak hunts run the suite)
and little on a loaded CI box. `assert_within` skips the BOUND, never the test: measure, run every deterministic assertion, then call it last.

    t0 = time.monotonic()
    result = work()
    took = time.monotonic() - t0
    self.assertEqual(result, ...)            # deterministic parts always run
    assert_within(self, 2.5, took)           # skipped while tracemalloc is tracing

Scaling: OSS_TEST_TIME_FACTOR (a number > 0, default 1) multiplies every bound, for a slow CI box. Unset, empty or invalid means 1. tests/test_wallclock_lint.py fails any
test that compares a time delta without this helper."""
import os
import tracemalloc

FACTOR_ENV = "OSS_TEST_TIME_FACTOR"


def factor():
    try:
        f = float(os.environ.get(FACTOR_ENV) or 1.0)
    except ValueError:
        return 1.0
    return f if f > 0 else 1.0


def bound(seconds):
    return seconds * factor()


def assert_within(test, seconds, elapsed, msg=None):
    """Assert `elapsed` < `seconds` (times the env factor), unless tracemalloc is tracing, when the bound is skipped (and only the bound)."""
    if tracemalloc.is_tracing():
        return
    test.assertLess(elapsed, bound(seconds), msg or f"took {elapsed:.3f} s, bound {bound(seconds):g} s")
