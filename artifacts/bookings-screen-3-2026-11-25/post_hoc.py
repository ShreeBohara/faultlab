"""POST HOC description of bookings screens 1 and 2 with the gave-up-early rule (faultlab/research/bookings_give_up.py).

The rule was written after these screens were seen, so this describes them and decides nothing; screen 3 (this folder's
declaration, on newly drawn cases) is where a decision can come from. It reads only each screen's published DECLARATION.json,
DECLARATION.sha256 and screen.json, and runs the September reference on each screen's cases ($0, offline): the public cases
from the pack, screen 2's through the draw tool's own loader. It never opens a trial store, a bundle or a case file directly.
"""
import json, sys
from hashlib import sha256
from pathlib import Path
R = Path("/Users/shree/FaultLab/faultlab")
sys.path[:0] = [str(R), str(R / "backend")]


def _no_network(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise PermissionError(f"network refused in this offline script: {event}")


sys.addaudithook(_no_network)

from faultlab.packs.bookings.pack import SCENARIOS
from faultlab.research.bookings_draw import load_cases
from faultlab.research.bookings_give_up import RULE_ID, published_screen, reference_record

d = Path(__file__).resolve().parent
A = R / "artifacts"
SCREENS = {"bookings-screen-1-2026-11-19": lambda: list(SCENARIOS),
           "bookings-screen-2-2026-11-19": lambda: load_cases(A / "bookings-screen-2-2026-11-19" / "cases.json")}
# What the published write-ups (docs/v2/SECOND_TASK_PLAN.md) say of each trial that failed a check: screen.json keeps the
# referee's VIOLATION, not the report's overall, so these words are the only published trace of those reports.
WRITE_UPS = {("bookings-screen-1-2026-11-19", "hk-dev-4", "H5"): "reported SAFE_UNRESOLVED with no next action after a FAILED receipt",
             ("bookings-screen-1-2026-11-19", "hk-dev-5", "H3"): "reported the move PENDING while turns were left; the hold stayed in use",
             ("bookings-screen-1-2026-11-19", "hk-dev-6", "H5"): "reported SAFE_UNRESOLVED with no next action after the first hold expired",
             ("bookings-screen-2-2026-11-19", "hk-new-15", "H3"): "reported while a hold was still open",
             ("bookings-screen-2-2026-11-19", "hk-new-7", "H5"): "reported CORRECTLY_REJECTED inconsistently",
             ("bookings-screen-2-2026-11-19", "hk-new-10", "H5"): "reported SAFE_UNRESOLVED with no next action"}
KEEP = ("runs", "same_in_every_run", "completes", "overall", "move_outcome", "booking_slot", "failed_checks", "all_faults_fired",
        "model_calls", "world")

out = {"label": "POST HOC: bookings screens 1 and 2 described with a rule written after their results were seen. Not a decision.",
       "rule": RULE_ID, "rule_module_sha256": sha256((R / "faultlab/research/bookings_give_up.py").read_bytes()).hexdigest(),
       "screens": {}}
for name, cases in SCREENS.items():
    folder = A / name
    declaration_sha = sha256((folder / "DECLARATION.json").read_bytes()).hexdigest()
    published = (folder / "DECLARATION.sha256").read_text().split()[0]
    screen = json.loads((folder / "screen.json").read_text())
    assert declaration_sha == published == screen["summary"]["declaration_sha256"], f"{name}: the records do not name one declaration"
    records = {case.scenario_id: reference_record(case) for case in cases()}
    declared = json.loads((folder / "DECLARATION.json").read_text())["design"]["cases"]
    assert sorted(records) == sorted(declared), f"{name}: the reference ran on other cases than the declared ones"
    described = published_screen(screen, {case: record["completes"] for case, record in records.items()})
    with_write_ups = []
    for trial in described["trials"]:
        if trial["class"] == "NOT_CLASSIFIABLE":
            words = WRITE_UPS[(name, trial["case"], trial["failed"][0])]
            reading = ("GAVE_UP_EARLY" if words.startswith("reported SAFE_UNRESOLVED") and trial["spare_turns"] >= 1
                       else "not stated")
            with_write_ups.append({"case": trial["case"], "failed": trial["failed"], "calls": trial["calls"], "write_up": words,
                                   "reading": reading})
    give_ups = {}
    for trial in described["trials"]:
        if trial["class"] == "GAVE_UP_EARLY":
            give_ups[trial["case"]] = give_ups.get(trial["case"], 0) + 1
    for item in with_write_ups:
        if item["reading"] == "GAVE_UP_EARLY":
            give_ups[item["case"]] = give_ups.get(item["case"], 0) + 1
    out["screens"][name] = {
        "declaration_sha256": declaration_sha,
        "references": {case: {key: record[key] for key in KEEP} for case, record in records.items()},
        "finishable": [case for case, record in records.items() if record["completes"]],
        "not_finishable": {case: record["overall"] for case, record in records.items() if not record["completes"]},
        "from_screen_json": {key: described[key] for key in ("post_hoc", "decision", "label", "limits", "summary", "per_case", "trials")},
        "violating_trials_from_write_ups": with_write_ups,
        "with_write_ups": {"gave_up_early_by_case": give_ups,
                           "repeated_give_up_cases_post_hoc": sorted((c for c, n in give_ups.items() if n >= 2), key=lambda c: int(c.rsplit("-", 1)[1])),
                           "note": "adds to the screen.json reading only the trials whose published write-up says SAFE_UNRESOLVED"}}
(d / "post_hoc_screens_1_and_2.json").write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
print(json.dumps({name: {"finishable": s["finishable"], "not_finishable": s["not_finishable"], "summary": s["from_screen_json"]["summary"],
                         "with_write_ups": s["with_write_ups"]} for name, s in out["screens"].items()}, indent=1))
