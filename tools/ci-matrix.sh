#!/bin/sh
# TOOL-CI-04: run the leak-gated suite on Python 3.11, 3.12, 3.13 and 3.14 at the same time.
# Each version gets its own tree, HOME, TMPDIR and OSS_HOME, so the four runs do not share a
# uv lockfile, a temp dir, a unix socket or a port. UV_CACHE_DIR stays shared (uv locks it).
# A nonzero status, or a ResourceWarning in that version's log, stops the build, names the
# version and prints the tail of its log. A green build prints one summary line per version.
#
# OSS_CI_MATRIX_CMD, when set, replaces the uv invocation (the unit test uses this). The
# command sees OSS_CI_PY, HOME, TMPDIR and OSS_HOME.
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/oss-ci-matrix.XXXXXX")
trap 'rm -rf "$work"' EXIT

echo "ci-matrix start $(date -u +%Y-%m-%dT%H:%M:%SZ)"

launch() {
    ver=$1
    dir=$work/$ver
    mkdir -p "$dir/home" "$dir/tmp" "$dir/oss"
    (
        set +e
        start=$(date +%s)
        {
            set -e
            echo "python $ver start $(date -u +%Y-%m-%dT%H:%M:%SZ)"
            # OSS_CI_MATRIX_CHILD stops the child test.sh from starting another matrix.
            export HOME="$dir/home" TMPDIR="$dir/tmp" OSS_HOME="$dir/oss" OSS_CI_PY="$ver" OSS_CI_MATRIX_CHILD=1
            if [ -n "${OSS_CI_MATRIX_CMD:-}" ]; then
                sh -c "$OSS_CI_MATRIX_CMD"
            else
                mkdir -p "$dir/tree"
                tar -C "$root" --exclude .git --exclude .venv -cf "$dir/src.tar" .
                tar -C "$dir/tree" -xf "$dir/src.tar"
                cd "$dir/tree"
                case "$ver" in
                    3.11) OSS_TEST_CMD='uv run --python 3.11 python' sh tools/test.sh ;;
                    3.12) OSS_TEST_CMD='uv run --python 3.12 python' sh tools/test.sh ;;
                    3.13) OSS_TEST_CMD='uv run --python 3.13 python' sh tools/test.sh ;;
                    3.14) OSS_TEST_CMD='uv run --python 3.14 python' sh tools/test.sh ;;
                    *) echo "ci-matrix: unknown version $ver" >&2; exit 2 ;;
                esac
            fi
        } > "$dir/log" 2>&1
        rc=$?
        end=$(date +%s)
        printf '%s\n' "$rc" > "$dir/rc"
        printf '%s\n' "$((end - start))" > "$dir/wall"
        exit 0
    ) &
}

for ver in 3.11 3.12 3.13 3.14; do
    launch "$ver"
done
wait || true

bad=0
for ver in 3.11 3.12 3.13 3.14; do
    dir=$work/$ver
    rc=$(cat "$dir/rc" 2>/dev/null || printf '1\n')
    wall=$(cat "$dir/wall" 2>/dev/null || printf '0\n')
    log=$dir/log
    case $rc in ''|*[!0-9]*) rc=1 ;; esac
    if [ -f "$log" ] && grep -q 'ResourceWarning' "$log"; then
        echo "python $ver: ResourceWarning in the log, exit $rc (wall ${wall}s)"
        echo "--- python $ver log tail ---"
        tail -n 50 "$log"
        bad=1
        continue
    fi
    if [ "$rc" -ne 0 ]; then
        echo "python $ver: exit $rc (wall ${wall}s)"
        echo "--- python $ver log tail ---"
        if [ -f "$log" ]; then
            tail -n 50 "$log"
        fi
        bad=1
        continue
    fi
    ran=$(grep 'Ran [0-9][0-9]* test' "$log" | tail -n 1 || true)
    if [ -n "$ran" ]; then
        echo "python $ver: $ran, wall ${wall}s"
    else
        echo "python $ver: exit 0, wall ${wall}s"
    fi
done

echo "ci-matrix end $(date -u +%Y-%m-%dT%H:%M:%SZ)"
exit "$bad"
