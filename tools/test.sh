#!/bin/sh
# The one way to run the oss-client tests, the way CI runs them (ci/buildspec-ci.yml: Python 3.13, the package installed
# with its dependencies, then `python -m unittest discover -s tests`). Lanes and QA use this, so a failure here is a real one,
# not an environment difference (system python3 without `cryptography` fails tests.test_store at import).
#
#   tools/test.sh                      the whole suite
#   tools/test.sh -v                   extra arguments go to unittest discover
#   tools/test.sh -p 'test_status*.py' a subset
#
# ResourceWarning is an error here (see the end of this file); CI's buildspec runs plain `unittest discover`.
# Idempotent: creates .venv once, reinstalls only when pyproject.toml or the Python changed. Exit status is unittest's.
# Never touches your HOME config: pip ignores user and global pip config, and nothing is written outside the repo's .venv
# (pip's download cache aside).
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"

want=${OSS_TEST_PYTHON:-3.13}          # CI's Python minor version; override with OSS_TEST_PYTHON=3.12 etc.
py=
for cand in "python$want" python3; do
    if command -v "$cand" >/dev/null 2>&1; then py=$cand; break; fi
done
[ -n "$py" ] || { echo "tools/test.sh: no python3 on PATH" >&2; exit 2; }
"$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' ||
    { echo "tools/test.sh: $py is older than 3.11 (pyproject requires >=3.11)" >&2; exit 2; }
if [ "$py" != "python$want" ]; then
    echo "tools/test.sh: python$want not found; using $("$py" -c 'import platform; print(platform.python_version())') (CI uses $want)" >&2
fi

venv=.venv
tag=$("$py" -c 'import sys; print("%d.%d" % sys.version_info[:2])')
sum=$(cksum < pyproject.toml | tr -d ' \t')
stamp="$venv/.oss-test-stamp"
if [ ! -x "$venv/bin/python" ] || [ "$(cat "$stamp" 2>/dev/null || true)" != "$tag $sum" ]; then
    if [ -x "$venv/bin/python" ] && [ "$("$venv/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')" != "$tag" ]; then
        rm -rf "$venv"                  # a venv built by another Python minor: rebuild, do not mix
    fi
    [ -x "$venv/bin/python" ] || "$py" -m venv "$venv"
    PIP_CONFIG_FILE=/dev/null PIP_DISABLE_PIP_VERSION_CHECK=1 "$venv/bin/python" -m pip install -q -e .
    printf '%s %s\n' "$tag" "$sum" > "$stamp"
fi

# MCP-CLOSE-01: ResourceWarning is promoted to an error, so a leaked file, socket, sqlite connection or HTTP error body fails
# at the line that leaked it. Python reports a warning raised while an object is being collected as "Exception ignored" and
# does not fail the test, so the output is also scanned: any ResourceWarning in it fails the run, even if unittest said OK.
out=$(mktemp "${TMPDIR:-/tmp}/oss-test.XXXXXX")
rcf=$(mktemp "${TMPDIR:-/tmp}/oss-test-rc.XXXXXX")
trap 'rm -f "$out" "$rcf"' EXIT
( "$venv/bin/python" -W error::ResourceWarning -m unittest discover -s tests "$@" 2>&1; echo $? > "$rcf" ) | tee "$out"
rc=$(cat "$rcf")
if grep -q 'ResourceWarning' "$out"; then
    echo "tools/test.sh: ResourceWarning in the test output (a leaked file, socket or connection); see above" >&2
    [ "$rc" -ne 0 ] || rc=1
fi
exit "$rc"
