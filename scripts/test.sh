#!/usr/bin/env bash
# Offline checks, no provider calls: backend tests, frontend unit tests, production build and browser tests.
# Every stage runs even when an earlier one fails; a summary lists each stage's result, and the exit
# status is non-zero if any stage failed. Name stages to run a subset, e.g. ./scripts/test.sh backend
# (CI runs them as separate jobs). While you work, ./scripts/test.sh core runs all backend tests but the slow ones.
# The browser stage starts its own dashboard on FAULTLAB_DASHBOARD_PORT (default 5173).
# Ctrl+C stops the whole run at once (exit 130); later stages do not start.
set -uo pipefail
trap 'printf "\nInterrupted; later stages not run.\n" >&2; exit 130' INT
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
ALL_STAGES="backend frontend build browser"

# Not in ALL_STAGES, run only when named:
#   core, slow1 to slow5   the backend stage in six pieces that share no test and leave none out
#   bookings               the September bookings task's own tests (taskpacks/)
#   scripts                the tests of four experiment runners (scripts/tests), all but the eight named below
#   experiments            the research experiment tests (tests/experiments)
SLOW_PARTS=5
OPTIONAL_STAGES="core slow1 slow2 slow3 slow4 slow5 bookings scripts experiments"
run_backend() { cd "$ROOT/backend" && "$ROOT/.venv/bin/python" -m pytest; }
run_core() { cd "$ROOT/backend" && "$ROOT/.venv/bin/python" -m pytest -m "not experiment and not slow"; }
# Part N holds what is marked slow(part=N) and is in no earlier part. The last part takes every slow test that is left,
# so one marked with a wrong part, or with none, still runs, and runs once.
run_slow() {
  local part="$1" earlier expression="not experiment and slow"
  [[ "$part" -eq "$SLOW_PARTS" ]] || expression+="(part=$part)"
  for ((earlier = 1; earlier < part; earlier++)); do expression+=" and not slow(part=$earlier)"; done
  cd "$ROOT/backend" && "$ROOT/.venv/bin/python" -m pytest -m "$expression"
}
run_slow1() { run_slow 1; }
run_slow2() { run_slow 2; }
run_slow3() { run_slow 3; }
run_slow4() { run_slow 4; }
run_slow5() { run_slow 5; }
# -B: these tests write no bytecode into the repository (taskpacks/bookings_move_with_hold/README.md).
run_bookings() { cd "$ROOT" && "$ROOT/.venv/bin/python" -B -m pytest taskpacks/bookings_move_with_hold/tests; }
# Left out: these expect a paid run to be refused when the settings carry no verified price. Since 2026-10-10 (be2a558)
# the price table in backend/app/providers/pricing.json supplies the same verified price instead, so the run is priced and
# not refused. Details: docs/v2/TEST_TRIAGE.md.
run_scripts() {
  local runner change leave_out=()
  local refused="scripts/tests/test_runtime_replication.py::test_unpriced_mismatched_or_underfunded_run_is_refused"
  for runner in run_runtime_replication.py run_service_reliability.py; do
    for change in change0 change1 change2 change4; do
      leave_out+=(--deselect "${refused}[$runner-$change]")
    done
  done
  cd "$ROOT/backend" && "$ROOT/.venv/bin/python" -m pytest ../scripts/tests "${leave_out[@]}"
}
run_experiments() { cd "$ROOT/backend" && "$ROOT/.venv/bin/python" -m pytest -m experiment tests/experiments; }
run_frontend() { cd "$ROOT/frontend" && npm test; }
run_build() { cd "$ROOT/frontend" && npm run build; }
run_browser() { cd "$ROOT/frontend" && npm run test:browser; }

stages=("$@")
if [[ ${#stages[@]} -eq 0 ]]; then
  # shellcheck disable=SC2206
  stages=($ALL_STAGES)
fi
for stage in "${stages[@]}"; do
  case " $ALL_STAGES $OPTIONAL_STAGES " in
    *" $stage "*) ;;
    *) printf 'Unknown stage %s. Stages: %s (optional: %s)\n' "$stage" "$ALL_STAGES" "$OPTIONAL_STAGES" >&2; exit 2 ;;
  esac
done

summary=()
failed=0
for stage in "${stages[@]}"; do
  printf '\n==> %s\n' "$stage"
  started=$SECONDS
  # A subshell keeps each stage's directory change to itself.
  if ( "run_$stage" ); then
    summary+=("PASSED  $stage ($((SECONDS - started)) s)")
  else
    code=$?
    summary+=("FAILED  $stage (exit $code, $((SECONDS - started)) s)")
    failed=1
  fi
done

printf '\nOffline check summary:\n'
for line in "${summary[@]}"; do
  printf '  %s\n' "$line"
done
if [[ $failed -ne 0 ]]; then
  printf 'At least one stage failed; see its output above.\n'
fi
exit "$failed"
