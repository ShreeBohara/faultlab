#!/usr/bin/env bash
# Build both distributions, `faultlab` and `effectsafe`: a source archive and a wheel of each.
#   ./packaging/build.sh [OUTPUT_DIR]      (default: dist/, which git ignores)
# Builds the current commit, from a temporary copy of its files, and refuses while anything is uncommitted: a file nobody
# committed can neither ship nor go unnoticed. Each wheel is built from its own source archive, so both are proven usable.
# Needs git and uv; uploads nothing.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/dist}"
command -v uv >/dev/null || { echo "packaging/build.sh needs uv: https://docs.astral.sh/uv/" >&2; exit 2; }

if ! top="$(git -C "$ROOT" rev-parse --show-toplevel)" || ! [[ "$top" -ef "$ROOT" ]]; then
  echo "packaging/build.sh builds a commit, and $ROOT is not a git checkout" >&2
  exit 2
fi
changes="$(git -C "$ROOT" status --porcelain --untracked-files=all)"
if [[ -n "$changes" ]]; then
  printf 'packaging/build.sh builds a clean commit. Commit or remove these first:\n%s\n' "$changes" >&2
  exit 2
fi
COMMIT="$(git -C "$ROOT" rev-parse HEAD)"

SOURCE="$(mktemp -d "${TMPDIR:-/tmp}/faultlab-build.XXXXXX")"
# The bash 3.2 of macOS ends with 0 when an unset variable stops a script that has an EXIT trap, and the trap sees 0 too.
# So only a run that reached the last line may end with 0.
finished=""
cleanup() {
  local status=$?
  rm -rf -- "$SOURCE"
  [[ -n "$finished" || $status -ne 0 ]] || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
# Only what a build reads. The rest of the repository, saved evidence included, is never copied.
git -C "$ROOT" archive --format=tar "$COMMIT" -- .gitignore LICENSE pyproject.toml packaging faultlab effectsafe taskpacks \
  backend/app/contracts/models.py backend/app/contracts/task_text.py backend/app/referee/checks.py | tar -xf - -C "$SOURCE"

mkdir -p "$OUT"
OUT="$(cd -- "$OUT" && pwd)"
printf 'Building commit %s\n' "$COMMIT"
uv build --no-config --out-dir "$OUT" "$SOURCE/effectsafe"
uv build --no-config --out-dir "$OUT" "$SOURCE"
finished=1
