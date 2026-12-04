#!/usr/bin/env bash
# In-place upgrade test: old plugin release -> the current commit, through
# OctoPrint's Software Update plugin. See upgrade.py for what is checked.
#
#   tests/e2e/upgrade.sh                         # default matrix, from 4.2.3
#   tests/e2e/upgrade.sh 2.0.2:3.13              # one OctoPrint/Python combination
#   E2E_OLD_REF=4.2.2 tests/e2e/upgrade.sh       # upgrade from another release
#
# The new version is HEAD (committed changes only), packaged with
# scripts/build-zip.sh. Needs Docker and network access: the update runs pip
# with OctoPrint's normal arguments, which fetches build dependencies from
# PyPI. All SimplyPrint and Sentry hostnames resolve to the container itself,
# so nothing reaches SimplyPrint. Results go to tests/e2e/results/upgrade/.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
matrix=("$@")
if [ ${#matrix[@]} -eq 0 ]; then
    # 2.0.2: users who updated OctoPrint first. 1.11.7 on Python 3.11: the
    # current SimplyPi image. 1.9.3 on Python 3.7: older OctoPi installs.
    matrix=(2.0.2:3.13 1.11.7:3.11 1.9.3:3.7)
fi
old_ref="${E2E_OLD_REF:-4.2.3}"
new_version="$(sed -n 's/^version = "\(.*\)"/\1/p' "$repo/pyproject.toml" | head -1)"

"$repo/scripts/build-zip.sh" >/dev/null
ctx="$here/results/upgrade/build"
rm -rf "$ctx"
mkdir -p "$ctx/dist"
git -C "$repo" archive --format=zip --prefix="OctoPrint-SimplyPrint-$old_ref/" "$old_ref" > "$ctx/old.zip"
# Software Update downloads "<target version>.zip", like GitHub's archives.
cp "$repo/dist/SimplyPrint-$new_version.zip" "$ctx/dist/$new_version.zip"
cp "$here/scenario.py" "$here/upgrade.py" "$ctx/"

cpu_args=()
if [ -n "${HEAVY_CORES:-}" ]; then
    cpu_args=(--cpuset-cpus "$HEAVY_CORES")
fi
hosts=()
for h in ws.simplyprint.io testws2.simplyprint.io simplyprint.io api.simplyprint.io \
         testapi.simplyprint.io apirewrite.simplyprint.io request.simplyprint.io \
         livestream.simplyprint.io ai.simplyprint.io \
         o1102514.ingest.sentry.io o1102514.ingest.us.sentry.io; do
    hosts+=(--add-host "$h:127.0.0.1")
done

summary=()
status=0
for entry in "${matrix[@]}"; do
    op_version="${entry%%:*}"
    py_version="${entry#*:}"
    [ "$py_version" = "$entry" ] && py_version=3.13
    image="simplyprint-octoprint-upgrade:${op_version}-py${py_version}-from-${old_ref}"
    out="$here/results/upgrade/${old_ref}-to-${new_version}/octoprint-${op_version}"
    rm -rf "$out"
    mkdir -p "$out"
    pins=""
    case "$op_version" in
        1.[0-9].*|1.10.*) pins="limits==3.*" ;;
    esac

    echo "=== Building $image"
    docker build -q -f "$here/Dockerfile.upgrade" \
        --build-arg "OCTOPRINT_VERSION=$op_version" \
        --build-arg "PYTHON_VERSION=$py_version" \
        --build-arg "EXTRA_PINS=$pins" \
        -t "$image" "$ctx" >/dev/null

    echo "=== Upgrade $old_ref -> $new_version on OctoPrint $op_version (Python $py_version)"
    set +e
    docker run --rm "${cpu_args[@]}" "${hosts[@]}" \
        -e "E2E_OLD_VERSION=$old_ref" -e "E2E_NEW_VERSION=$new_version" \
        -v "$out:/results" "$image" | tee "$out/summary.txt"
    rc=${PIPESTATUS[0]}
    set -e
    if [ "$rc" -eq 0 ]; then
        summary+=("PASS  OctoPrint $op_version (Python $py_version)")
    else
        summary+=("FAIL  OctoPrint $op_version (Python $py_version): $rc check(s) failed, see $out")
        status=1
    fi
done

echo
echo "=== Upgrade summary ($old_ref -> $new_version)"
printf '  %s\n' "${summary[@]}"
exit $status
