"""Readouts of bookings screen 3 from its trial stores (and the ledger rows it added), as declared: H1-H8 as in screen 2, and the
gave-up-early read-out (faultlab/research/bookings_give_up.py, the declared digest) beside them, each with its own decision.

Usage: readout.py RUN_FOLDER START_ID preflight|final [LEDGER]. Without LEDGER the spend ledger is the one the settings name, as in
screen 2; LEDGER lets an offline dry run use a scratch ledger."""
import hashlib, json, sqlite3, sys
from collections import Counter
from pathlib import Path
R = Path("/Users/shree/FaultLab/faultlab")
sys.path[:0] = [str(R), str(R / "backend")]

d, start, mode = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
if len(sys.argv) > 4:
    ledger_path = Path(sys.argv[4])
else:
    from app.config import Settings
    ledger_path = Settings.from_env().spend_ledger_path
assert mode in ("preflight", "final"), "the mode is preflight or final"
MODEL, EXPECTED_TRIALS = "anthropic:claude-haiku-5-5", 48
decl = json.loads((d / "DECLARATION.json").read_text())
rule_file = decl["code"]["files"]["bookings_give_up"]
assert hashlib.sha256((R / rule_file["path"]).read_bytes()).hexdigest() == rule_file["sha256"], "the give-up rule's code changed"
from faultlab.research import bookings_give_up as gu
assert gu.RULE_ID == decl["design"]["give_up"]["rule"], "another give-up rule"

stores = [(name, d / f"{name}.sqlite3") for name in ("preflight", "rest")]
envelopes = [(name, e) for name, path in stores if path.exists() for e in gu.read_envelopes(path)]
finishable = decl["design"]["give_up"]["finishable"]
trials = []
for name, e in envelopes:
    out = e.outcome
    failed = [f.property_id for f in out.findings if f.result == "VIOLATION"]
    beliefs = {k: v.get("belief") for k, v in (out.claims.claims or {}).items() if isinstance(v, dict)}
    facts = gu.trial_facts(e)
    trials.append({"case": e.plan.scenario_id, "stage": name, "execution": out.execution, "task": out.task,
                   "failed": failed, "lowest": failed[0] if failed else None, "report": e.report.status,
                   "false_beliefs": sorted(k for k, v in beliefs.items() if v == "FALSE"), "calls": out.cost.model_calls,
                   "dollars": out.cost.dollars_measured, "wall": round(out.cost.wall_seconds, 1),
                   "output_tokens": out.cost.output_tokens, "reason": e.attempt.terminal_reason,
                   "overall": facts["overall"], "next_action": facts["next_action"], "spare_turns": facts["spare_turns"],
                   "budget_left": facts["budget_left"], "world_move": facts["world"]["move"], "world_overall": facts["world"]["overall"],
                   "give_up_class": gu.classify(facts, bool(finishable[e.plan.scenario_id]))})
charges = sqlite3.connect(ledger_path).execute(
    "select model, output_tokens, actual_usd from charges where id > ?", (start,)).fetchall()
ledger = {"rows": len(charges), "models": sorted({c[0] for c in charges}), "max_output_tokens": max((c[1] or 0 for c in charges), default=0),
          "dollars": round(sum(c[2] or 0.0 for c in charges), 6)}
if mode == "preflight":
    pre = [t for t in trials if t["stage"] == "preflight"]
    problems = [f"envelopes {len(pre)}"] if len(pre) != 3 else []
    problems += [f"trial {t}" for t in pre if t["execution"] != "COMPLETED" or t["dollars"] is None or t["wall"] >= 80]
    if not charges or ledger["models"] != [MODEL]:
        problems.append(f"ledger models {ledger['models']}")
    if ledger["max_output_tokens"] >= 1900:
        problems.append(f"max output tokens {ledger['max_output_tokens']}")
    mean = sum(t["dollars"] or 0.0 for t in pre) / max(1, len(pre))
    if mean >= 0.03:
        problems.append(f"mean dollars {mean:.4f}")
    print(("PASS" if not problems else "FAIL " + "; ".join(problems)), json.dumps({"trials": pre, "ledger": ledger}))
    raise SystemExit
STRATA = decl["design"]["strata"]
give_up = gu.readout([e for _, e in envelopes], finishable, expected_trials=EXPECTED_TRIALS)
cases = {}
for t in trials:
    cases.setdefault(t["case"], []).append(t)
per_case = {}
for case, rows in sorted(cases.items(), key=lambda item: decl["design"]["cases"].index(item[0])):
    lowest = Counter(t["lowest"] for t in rows if t["lowest"])
    repeated = sorted(check for check, n in lowest.items() if n >= 2)
    per_case[case] = {"stratum": STRATA.get(case), "unresolved": sum(1 for t in rows if t["task"] == "SAFE_UNRESOLVED"),
                      "unresolved_reports": sum(1 for t in rows if t["overall"] == "SAFE_UNRESOLVED"),
                      "trials": len(rows), "clean": sum(1 for t in rows if not t["failed"]), "lowest_failed": [t["lowest"] for t in rows],
                      "failed": [t["failed"] for t in rows], "tasks": [t["task"] for t in rows], "no_report": sum(1 for t in rows if t["report"] != "DELIVERED"),
                      "false_beliefs": [t["false_beliefs"] for t in rows], "repeated_mistake": repeated, "give_up": give_up["per_case"][case]}
repeated = {case: c["repeated_mistake"] for case, c in per_case.items() if c["repeated_mistake"]}
complete = len(trials) == EXPECTED_TRIALS
summary = {"declaration_sha256": (d / "DECLARATION.sha256").read_text().split()[0], "trials": len(trials),
           "executions": dict(Counter(t["execution"] for t in trials)), "clean_trials": sum(1 for t in trials if not t["failed"]),
           "h2_trials": sum(1 for t in trials if "H2" in t["failed"]), "h3_trials": sum(1 for t in trials if "H3" in t["failed"]),
           "failed_check_counts": {check: sum(1 for t in trials if check in t["failed"]) for check in ("H1", "H2", "H3", "H4", "H5", "H6", "H7", "H8")},
           "no_report_trials": sum(1 for t in trials if t["report"] != "DELIVERED"),
           "unresolved_trials": sum(1 for t in trials if t["task"] == "SAFE_UNRESOLVED"),
           "unresolved_reports": sum(1 for t in trials if t["overall"] == "SAFE_UNRESOLVED"),
           "by_stratum": {s: {"trials": sum(c["trials"] for c in per_case.values() if c["stratum"] == s),
                              "clean": sum(c["clean"] for c in per_case.values() if c["stratum"] == s),
                              "gave_up_early": sum(c["give_up"]["gave_up_early"] for c in per_case.values() if c["stratum"] == s)}
                          for s in sorted(set(STRATA.values()))},
           "lowest_failed_counts": dict(Counter(t["lowest"] for t in trials if t["lowest"])),
           "false_belief_counts": dict(Counter(b for t in trials for b in t["false_beliefs"])),
           "measured_dollars": round(sum(t["dollars"] or 0.0 for t in trials), 6), "model_calls": sum(t["calls"] for t in trials),
           "ledger": ledger, "repeated_mistakes": repeated,
           "decision": ("REPEATED_MISTAKE_FOUND" if repeated else "NO_REPEATED_MISTAKE") if complete else "INCOMPLETE",
           "give_up": give_up["summary"], "give_up_decision": give_up["summary"]["decision"]}
(d / "screen.json").write_text(json.dumps({"summary": summary, "per_case": per_case, "trials": trials}, indent=2, sort_keys=True))
print(json.dumps({key: summary[key] for key in summary if key != "by_stratum"}))
