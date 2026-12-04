#!/usr/bin/env bash
# Run the plugin's end-to-end tests against one or more OctoPrint versions.
#
#   tests/e2e/run.sh                      # default matrix
#   tests/e2e/run.sh 2.0.2:3.13           # OctoPrint 2.0.2 on Python 3.13
#   E2E_REF=master tests/e2e/run.sh       # test a git ref instead of the working tree
#   E2E_SKIP_BROWSER=1 tests/e2e/run.sh   # skip the browser test (needs a ~2.6 GB image)
#   E2E_SKIP_BACKEND=1 tests/e2e/run.sh   # only run the browser test
#
# Needs Docker. Building an image downloads OctoPrint from PyPI; the tests run
# without internet access (--network none, or an --internal network for the
# browser test). Results (logs, fake-cloud transcript, screenshots) are written
# to tests/e2e/results/<ref>/octoprint-<version>/.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
matrix=("$@")
if [ ${#matrix[@]} -eq 0 ]; then
    # 1.11.1 is the last release before is_api_protected (1.11.2), so it
    # exercises the plugin's own permission checks.
    matrix=(2.0.2:3.13 1.11.8:3.12 1.11.1:3.12)
fi

context="$repo"
cleanup=()
if [ -n "${E2E_REF:-}" ]; then
    # Test a committed revision, but always with the current test files.
    context="$(mktemp -d)"
    cleanup+=("$context")
    git -C "$repo" archive "$E2E_REF" | tar -x -C "$context"
    mkdir -p "$context/tests/e2e"
    cp "$here/scenario.py" "$here/Dockerfile" "$here/Dockerfile.dockerignore" "$context/tests/e2e/"
fi
trap 'rm -rf "${cleanup[@]:-}"' EXIT

browser_image="simplyprint-octoprint-e2e-browser:1.56.0"

cpu_args=()
if [ -n "${HEAVY_CORES:-}" ]; then
    cpu_args=(--cpuset-cpus "$HEAVY_CORES")
fi

label="${E2E_REF:-worktree}"
label="${label//\//-}"
summary=()
status=0
for entry in "${matrix[@]}"; do
    op_version="${entry%%:*}"
    py_version="${entry#*:}"
    [ "$py_version" = "$entry" ] && py_version=3.13
    image="simplyprint-octoprint-e2e:${op_version}-py${py_version}-${label}"
    out="$here/results/${label}/octoprint-${op_version}"
    rm -rf "$out"
    mkdir -p "$out"

    # Releases before 1.11 don't pin these, and current versions break them.
    pins=""
    case "$op_version" in
        1.[0-9].*|1.10.*) pins="limits==3.*" ;;
    esac

    echo "=== Building $image"
    docker build -q -f "$here/Dockerfile" \
        --build-arg "OCTOPRINT_VERSION=$op_version" \
        --build-arg "PYTHON_VERSION=$py_version" \
        --build-arg "EXTRA_PINS=$pins" \
        -t "$image" "$context" >/dev/null

    rc=0
    if [ -z "${E2E_SKIP_BACKEND:-}" ]; then
        echo "=== Running e2e on OctoPrint $op_version (Python $py_version), ref: $label"
        set +e
        docker run --rm --network none "${cpu_args[@]}" \
            -v "$out:/results" "$image" | tee "$out/summary.txt"
        rc=${PIPESTATUS[0]}
        set -e
    fi

    browser_rc=0
    if [ -z "${E2E_SKIP_BROWSER:-}" ]; then
        echo "=== Browser test on OctoPrint $op_version"
        docker build -q -f "$here/Dockerfile.browser" -t "$browser_image" "$here" >/dev/null
        net="sp-e2e-$$-${op_version//./-}"
        mkdir -p "$out/browser"
        docker network create --internal "$net" >/dev/null
        docker run -d --rm --name "$net-op" --network "$net" --network-alias op \
            "${cpu_args[@]}" -v "$out/browser:/results" "$image" serve-first-run >/dev/null
        set +e
        docker run --rm --network "$net" "${cpu_args[@]}" \
            -v "$here/frontend.py:/frontend.py:ro" -v "$out/browser:/results" \
            "$browser_image" python3 /frontend.py http://op:5000/ /results \
            | tee "$out/browser/summary.txt"
        browser_rc=${PIPESTATUS[0]}
        set -e
        docker stop "$net-op" >/dev/null || true
        docker network rm "$net" >/dev/null || true
    fi

    if [ "$rc" -eq 0 ] && [ "$browser_rc" -eq 0 ]; then
        summary+=("PASS  OctoPrint $op_version (Python $py_version)")
    else
        summary+=("FAIL  OctoPrint $op_version (Python $py_version): $rc backend / $browser_rc browser check(s) failed, see $out")
        status=1
    fi
done

echo
echo "=== Summary ($label)"
printf '  %s\n' "${summary[@]}"
exit $status
