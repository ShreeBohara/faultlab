set -u
P=~/FaultLab_Runs/2026-11-25/bookings-screen-3
R=/Users/shree/FaultLab/faultlab
MODEL=anthropic:claude-haiku-5-5
cd "$R" || exit 9
( cd "$P" && [ -s DECLARATION.json ] && shasum -a 256 -c DECLARATION.sha256 >/dev/null 2>&1 ) || { echo "STOP no valid declaration"; exit 5; }
case "$(cat "$P/pilot_cap" 2>/dev/null)" in ''|*[!0-9.]*) echo "STOP no numeric pilot cap"; exit 5;; esac
if ls "$P"/*.sqlite3 >/dev/null 2>&1; then echo "STOP the run folder already holds a trial store"; exit 5; fi
export FAULTLAB_ACTOR_MODEL="$MODEL"
export FAULTLAB_MONTHLY_DOLLAR_CAP="$(cat "$P/pilot_cap")"
billing() { grep -q -i -E '(^|[^0-9a-z])402([^0-9a-z]|$)|insufficient credit|credit balance|billing' "$1"; }
# Before any call: the run scripts are the declared ones, and the ledger is where the declaration left it (same month, no row
# lost, and the process cap still leaves the whole $0.40 hard cap). Prints the ledger's highest id, the run's START_ID.
START_ID=$(.venv/bin/python -I - "$P" <<'PYI'
import hashlib, json, sqlite3, sys
from pathlib import Path
sys.path[:0] = ["/Users/shree/FaultLab/faultlab/backend"]
from app.config import Settings
from app.providers.spend import SpendLedger
P = Path(sys.argv[1])
decl = json.loads((P / "DECLARATION.json").read_text())
for name, digest in decl["scripts"]["run"].items():
    if hashlib.sha256((P / name).read_bytes()).hexdigest() != digest:
        print(f"STOP the run folder's {name} is not the declared one"); raise SystemExit
s = Settings.from_env()
summary, before = SpendLedger(s.spend_ledger_path).summary(), decl["ledger_before"]
cap = float((P / "pilot_cap").read_text())
if summary.month != before["month"] or cap != decl["money"]["monthly"]["process_cap_usd"]:
    print(f"STOP the month or the cap is not the declared one ({summary.month}, {cap})"); raise SystemExit
if cap - summary.committed < decl["money"]["hard_cap_usd"] - 1e-9:
    print(f"STOP the ledger moved since the declaration (committed {summary.committed:.4f}); redeclare the cap"); raise SystemExit
top = sqlite3.connect(s.spend_ledger_path).execute("select coalesce(max(id), 0) from charges").fetchone()[0]
if top < before["max_id"]:
    print(f"STOP the ledger's highest id {top} is below the declared {before['max_id']}"); raise SystemExit
print(top)
PYI
)
case "$START_ID" in ''|*[!0-9]*) echo "${START_ID:-STOP cannot read the ledger}"; exit 5;; esac
echo "$START_ID" > "$P/start_id"
run() { name=$1; .venv/bin/python -I "$P/run_stage.py" "$name" > "$P/$name.log" 2>&1; }
echo "$(date -u +%FT%TZ) preflight start (first drawn case x3; ledger rows after id $START_ID; process monthly cap $FAULTLAB_MONTHLY_DOLLAR_CAP)"
run preflight
code=$?
verdict=$(.venv/bin/python -I "$P/readout.py" "$P" "$START_ID" preflight)
echo "$(date -u +%FT%TZ) preflight exit $code: $verdict"
if billing "$P/preflight.log"; then echo "STOP billing message in preflight"; exit 4; fi
case "$verdict" in PASS*) ;; *) echo "STOP preflight failed"; exit 3;; esac
echo "$(date -u +%FT%TZ) rest start (15 cases x3)"
run rest
code=$?
echo "$(date -u +%FT%TZ) rest exit $code"
if billing "$P/rest.log"; then echo "STOP billing message in the run"; fi
echo "$(date -u +%FT%TZ) readout: $(.venv/bin/python -I "$P/readout.py" "$P" "$START_ID" final)"
