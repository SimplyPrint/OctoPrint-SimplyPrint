#!/usr/bin/env bash
# Build an installable plugin archive from the committed state of a git ref
# (default: HEAD). The result can be uploaded in OctoPrint's Plugin Manager
# or installed with pip, the same way GitHub release archives are.
#
#   scripts/build-zip.sh [ref]   ->   dist/SimplyPrint-<version>.zip
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ref="${1:-HEAD}"
cd "$repo"

if [ "$ref" = "HEAD" ] && [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "warning: uncommitted changes are not included in the archive" >&2
fi

version="$(git show "$ref:pyproject.toml" | sed -n 's/^version = "\(.*\)"/\1/p')"
name="SimplyPrint-${version}"
mkdir -p dist
git archive --format=zip --prefix="${name}/" -o "dist/${name}.zip" "$ref"
echo "dist/${name}.zip ($(git rev-parse --short "$ref"))"
