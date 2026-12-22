#!/usr/bin/env bash
# Build both distributions, `faultlab` and `effectsafe`: a source archive and a wheel of each.
#   ./packaging/build.sh [OUTPUT_DIR]      (default: dist/, which git ignores)
# Each wheel is built from its own source archive, so both are proven usable. Needs uv; uploads nothing.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/dist}"
command -v uv >/dev/null || { echo "packaging/build.sh needs uv: https://docs.astral.sh/uv/" >&2; exit 2; }
mkdir -p "$OUT"
OUT="$(cd -- "$OUT" && pwd)"
uv build --no-config --out-dir "$OUT" "$ROOT/effectsafe"
uv build --no-config --out-dir "$OUT" "$ROOT"
