#!/usr/bin/env bash
# Prove that a built release installs and works away from this repository. No provider calls, nothing is uploaded.
#   ./scripts/check_install.sh [PYTHON_VERSION...]        (default: 3.12 3.13)
#
# 1. Builds both distributions from the current commit, which must be clean, and checks the two wheels and two source
#    archives: only what may ship, exact copies of the orders checks, everything pinned at its sha256, licence, metadata,
#    and in every file no credentials, email addresses or folders on somebody's computer.
# 2. In a fresh environment per Python version, outside the repository, installs the two wheels and checks that both tasks
#    keep their fingerprints and are scored: correct agents clean, faulty agents caught, a foreign `app` package untouched.
# 3. Proves it can fail: with one byte added to the copied checker, or to the contracts it uses, both the wheel check and
#    the scoring check must fail.
#
# Needs git, uv and the named Python versions (it downloads neither). Packages come from PyPI into throwaway environments.
# Everything is made in one temporary folder and removed at the end. Exits non-zero on any failure.
set -euo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
VERSIONS=("$@")
[[ $# -gt 0 ]] || VERSIONS=(3.12 3.13)
command -v uv >/dev/null || { echo "check_install.sh needs uv: https://docs.astral.sh/uv/" >&2; exit 2; }
export UV_PYTHON_DOWNLOADS=never UV_NO_CONFIG=1

WORK="$(mktemp -d "${TMPDIR:-/tmp}/faultlab-install.XXXXXX")"
WORK="$(cd -- "$WORK" && pwd -P)"
# The bash 3.2 of macOS ends with 0 when an unset variable stops a script that has an EXIT trap, and the trap sees 0 too.
# So only a run that reached the last line may end with 0.
finished=""
cleanup() {
  local status=$? running
  running="$(jobs -p)"
  # shellcheck disable=SC2086
  [[ -z "$running" ]] || { kill $running 2>/dev/null || true; wait $running 2>/dev/null || true; }
  rm -rf -- "$WORK"
  [[ -n "$finished" || $status -ne 0 ]] || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

fail() { printf '\nFAILED: %s\n' "$1" >&2; exit 1; }
# A user's shell knows nothing about this repository: no inherited settings, no path back to it.
outside() { (cd -- "$WORK" && env -i PATH=/usr/bin:/bin HOME="$WORK" TMPDIR="$WORK" LANG=C.UTF-8 "$@"); }

printf '==> Build\n'
"$ROOT/packaging/build.sh" "$WORK/dist" >"$WORK/build.log" 2>&1 || { cat "$WORK/build.log" >&2; fail "the build"; }
grep '^Building commit ' "$WORK/build.log"

for version in "${VERSIONS[@]}"; do
  uv venv --quiet --python "$version" "$WORK/env-$version" || fail "no Python $version"
  uv pip install --quiet --python "$WORK/env-$version/bin/python" "$WORK"/dist/*.whl || fail "the install on Python $version"
done
FIRST="$WORK/env-${VERSIONS[0]}/bin/python"

printf '==> Contents of the wheels and source archives\n'
"$FIRST" -I "$ROOT/packaging/check_wheels.py" "$WORK/dist" --unpack "$WORK/unpacked" || fail "the contents"
if command -v gitleaks >/dev/null; then
  # Its report is read for the file and the rule only: one of the files is the orders checker, which is never shown.
  gitleaks dir --no-banner --redact --log-level warn --ignore-gitleaks-allow --report-format json --report-path "$WORK/leaks.json" \
    "$WORK/unpacked" || {
    "$FIRST" -I -c 'import json, sys; [print("PROBLEM ", x["File"], x["RuleID"]) for x in json.load(open(sys.argv[1]))]' "$WORK/leaks.json"
    fail "the secret scan"
  }
  echo "secret scan: clean (gitleaks and built-in patterns)"
else
  echo "secret scan: clean by the built-in patterns only; gitleaks is not installed"
fi

printf '==> Installed, outside the repository\n'
pids=()
for version in "${VERSIONS[@]}"; do
  outside "$WORK/env-$version/bin/python" -I "$ROOT/packaging/check_installed.py" "$ROOT/packaging/expected_digests.json" \
    "$WORK/work-$version" >"$WORK/$version.log" 2>&1 &
  pids+=($!)
done
failed=()
for index in "${!VERSIONS[@]}"; do
  wait "${pids[$index]}" || failed+=("${VERSIONS[$index]}")
  cat "$WORK/${VERSIONS[$index]}.log"
done
[[ ${#failed[@]} -eq 0 ]] || fail "the installed package on Python ${failed[*]}"

printf '==> The checks can fail\n'
expect_failure() {  # what must fail, the words its output must hold, the changed file, the command
  local what="$1" words="$2" file="$3" status=0
  shift 3
  "$@" >"$WORK/control.log" 2>&1 || status=$?
  if [[ $status -ne 1 ]] || ! grep -q "$words" "$WORK/control.log"; then
    cat "$WORK/control.log" >&2
    fail "$what did not notice the changed $file"
  fi
  printf '%s fails as it should: %s\n' "$what" "$(grep -m1 "$words" "$WORK/control.log" | cut -c1-200)"
}
for file in referee/checks.py contracts/models.py; do
  printf 'One byte added to the copied %s\n' "$file"
  tampered="$WORK/tampered-$(basename "$file" .py)"
  mkdir "$tampered"
  cp "$WORK"/dist/* "$tampered/"
  "$FIRST" -I - "$tampered"/faultlab-*.whl "faultlab/referee/_orders_checks/$file" <<'PYTHON'
import sys, zipfile
wheel_path, name = sys.argv[1:]
with zipfile.ZipFile(wheel_path) as wheel:
    files = {item: wheel.read(item) for item in wheel.namelist()}
files[name] += b"\n"
with zipfile.ZipFile(wheel_path, "w") as wheel:
    for item, data in files.items():
        wheel.writestr(item, data)
PYTHON
  expect_failure "The wheel check" "$file is not the pinned" "$file" "$FIRST" -I "$ROOT/packaging/check_wheels.py" "$tampered"
  uv pip install --quiet --no-deps --reinstall --python "$FIRST" "$tampered"/faultlab-*.whl
  expect_failure "The scoring check" "not scored.*$file" "$file" outside "$FIRST" -I "$ROOT/packaging/check_installed.py" \
    "$ROOT/packaging/expected_digests.json" "$tampered/work" --scoring-only
done

printf '\nInstall check passed on Python %s in %s s.\n' "${VERSIONS[*]}" "$SECONDS"
finished=1
