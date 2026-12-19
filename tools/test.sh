#!/bin/sh
# The one way to run the oss-client tests, the way CI runs them (tools/ci-matrix.sh runs this script on Python 3.11,
# 3.12, 3.13 and 3.14 at the same time). Lanes and QA use this, so a failure here is a real one,
# not an environment difference (system python3 without `cryptography` fails tests.test_store at import).
#
#   tools/test.sh                      the whole suite
#   tools/test.sh -v                   extra arguments go to unittest discover
#   tools/test.sh -p 'test_status*.py' a subset
#   OSS_TEST_CMD='uv run --python 3.13 python' tools/test.sh   use that interpreter command instead of building .venv (CI does)
#
# ResourceWarning is an error here (see the end of this file). CI runs this same gate on 3.11 through 3.14 at once.
# The poller runs main's buildspec, which calls this script once per version. Inside CodeBuild the first of
# those calls runs tools/ci-matrix.sh (all four at once) and the later calls reuse that result.
# Idempotent: creates .venv once, reinstalls only when pyproject.toml or the Python changed. Exit status is unittest's.
# Never touches your HOME config: pip ignores user and global pip config, and nothing is written outside the repo's .venv
# (pip's download cache aside).
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"

# main's buildspec is four sequential commands. Coalesce them only in CodeBuild, and only for the
# exact uv invocations that buildspec uses, so a local OSS_TEST_CMD stays a single run.
if [ -n "${CODEBUILD_BUILD_ID:-}" ] && [ -z "${OSS_CI_MATRIX_CHILD:-}" ] && [ "$#" -eq 0 ]; then
    case ${OSS_TEST_CMD:-} in
        'uv run --python 3.11 python'|'uv run --python 3.12 python'|'uv run --python 3.13 python'|'uv run --python 3.14 python')
            slot="/tmp/oss-ci-matrix.${CODEBUILD_BUILD_ID}"
            if mkdir "$slot" 2>/dev/null; then
                rc=0
                sh "$root/tools/ci-matrix.sh" || rc=$?
                printf '%s\n' "$rc" > "$slot/rc"
                exit "$rc"
            fi
            while [ ! -f "$slot/rc" ]; do
                sleep 1
            done
            rc=$(cat "$slot/rc")
            case $rc in ''|*[!0-9]*) rc=1 ;; esac
            exit "$rc"
            ;;
    esac
fi

if [ -n "${OSS_TEST_CMD:-}" ]; then
    # CI: the interpreter command comes from the caller (CodeBuild passes `uv run --python 3.13 python`, which already has the
    # package and its dependencies), so no venv is built and the same gate and output scan below apply. Words are split on purpose.
    # Interpreter builds go under the uv cache path the buildspec already keeps.
    if [ -n "${UV_CACHE_DIR:-}" ]; then
        UV_PYTHON_INSTALL_DIR=${UV_PYTHON_INSTALL_DIR:-$UV_CACHE_DIR/python}
        export UV_PYTHON_INSTALL_DIR
        mkdir -p "$UV_PYTHON_INSTALL_DIR"
        UV_LINK_MODE=${UV_LINK_MODE:-copy}
        export UV_LINK_MODE
    fi
    runner=$OSS_TEST_CMD
else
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
    runner=$venv/bin/python
fi

# MCP-CLOSE-01: ResourceWarning is promoted to an error, so a leaked file, socket, sqlite connection or HTTP error body fails
# at the line that leaked it. Python reports a warning raised while an object is being collected as "Exception ignored" and
# does not fail the test, so the output is also scanned: any ResourceWarning in it fails the run, even if unittest said OK.
out=$(mktemp "${TMPDIR:-/tmp}/oss-test.XXXXXX")
rcf=$(mktemp "${TMPDIR:-/tmp}/oss-test-rc.XXXXXX")
trap 'rm -f "$out" "$rcf"' EXIT
# `|| st=$?`: under set -e a failing run would otherwise end the subshell before its status was written
( st=0; $runner -W error::ResourceWarning -m unittest discover -s tests "$@" 2>&1 || st=$?; echo "$st" > "$rcf" ) | tee "$out"
rc=$(cat "$rcf")
case $rc in ''|*[!0-9]*) rc=1 ;; esac      # no status written: treat as a failure, never as success
if grep -q 'ResourceWarning' "$out"; then
    echo "tools/test.sh: ResourceWarning in the test output (a leaked file, socket or connection); see above" >&2
    [ "$rc" -ne 0 ] || rc=1
fi
exit "$rc"
