#!/usr/bin/env bash
# Compatibility entry point for the existing version argument.
set -euo pipefail
version="${1:?usage: package-standalone.sh VERSION [NEW-OUTPUT-DIRECTORY]}"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
grep -Fxq "VERSION=\"$version\"" "$repo/faceid/standalone/install.sh" || { echo "Installer version differs from $version" >&2; exit 1; }
exec python3 -B "$repo/faceid/release/package.py" build --edition faceid-standalone --out "${2:-$repo/dist/FaceID-Standalone-$version}"
