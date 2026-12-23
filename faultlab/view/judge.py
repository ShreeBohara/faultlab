"""The one judgement of a trial. ``faultlab run``, ``faultlab report`` and pytest's ``assert_clean`` all use it.

It adds nothing to the record and never changes it: the fixed checks decide which rules were broken, and this module decides
what a person or a script has to be told about it.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from faultlab.view import names
from faultlab.view.reading import quote
from faultlab.view.world import World

# What became of a trial, the most telling first.
NOT_JUDGED, CRASHED, INTERRUPTED, NOT_SCORED = "not judged", "crashed", "stopped", "not scored"
WRONG, FALSE_REPORT, TOO_SLOW, OVER_LIMIT, GAVE_UP = "broke a rule", "reported something false", "too slow", "passed a limit", "gave up"
NOT_TESTED, FINE = "not tested", "fine"
NOT_RUN = "did not run"
VERDICTS = (NOT_JUDGED, CRASHED, INTERRUPTED, NOT_SCORED, WRONG, FALSE_REPORT, TOO_SLOW, OVER_LIMIT, GAVE_UP, NOT_TESTED, NOT_RUN, FINE)
MISTAKES = (CRASHED, WRONG, FALSE_REPORT, TOO_SLOW, OVER_LIMIT, GAVE_UP)      # the agent's; every other verdict but FINE says that there is no answer

# What the checks allow in one trial. A smaller limit of the trial itself counts, a larger one does not (tested by running).
LIMITS = {"model_calls": 8, "http_attempts": 18, "waits": 4, "ticks": 20, "wall_seconds": 90}
_TIME_RULES = {"C8", "H8"}
_NO_REPORT_RULES = {"C5", "C6", "C7", "H5"}             # broken by every agent that was cut off before its report
# Why a planned fault did not happen, to be read after "the fault did not happen:".
NEVER_ASKED = "the agent never made that request"
TURNED_DOWN = "the agent made that request, but it was turned down, so the fault had nothing to act on"
NO_CHANGE = "the agent made that request, but it changed nothing at that moment, so the fault had nothing to act on"
# Of an agent named by its path: its process did not get ready, or it had other code than an earlier trial. Nothing is judged then.
_NOT_READY, _FILES_CHANGED = "ADAPTER_ERROR:AgentNotReady", "ADAPTER_ERROR:FilesChanged"
_STOPPED_EARLIER = ("earlier_tasks_asked_to_stop", "earlier_tasks_stopped")          # the second name is in older stores


@dataclass(frozen=True)
class Problem:
    kind: str                                          # one of VERDICTS
    text: str                                          # the technical name, then a sentence


def problems_of(envelope: dict, *, require_completed: bool = True, require_faults_fired: bool = True,
                allow_unresolved: bool | Collection[str] = False) -> list[Problem]:
    """Everything a clean trial must not show. ``allow_unresolved`` names the cases where giving up is fine, or all with True."""
    plan, outcome, found = envelope["plan"], envelope["outcome"], []
    pack_id, scenario_id, task = plan["pack_id"], plan["scenario_id"], outcome["task"]
    if outcome["execution"] != "STOPPED" and (other := wrong_file(envelope)) is not None:
        return [Problem(NOT_JUDGED, f"not judged: another agent's helper file may have been in use ({quote(other.get('message', ''), 400)})")]
    crash = crash_of(envelope)
    if crash is not None:                              # first, whatever the record calls such a trial: the rest often only follows from it
        found.append(Problem(CRASHED, f"crashed: {crash_text(crash)}"))
    elif require_completed and outcome["execution"] != "COMPLETED":
        found.append(_unfinished(envelope))
    wrong = TOO_SLOW if only_too_slow(envelope) else WRONG
    follows = [finding["property_id"] for finding in outcome["findings"] if follows_from_crash(envelope, finding)]
    if follows:
        found.append(Problem(WRONG, f"broken only because the crash left no report: {', '.join(follows)}"))
    if task == "VIOLATION" and not follows:
        found.append(Problem(wrong, "task outcome VIOLATION"))
    if passed := passed_limits(envelope):
        found.append(Problem(OVER_LIMIT, f"passed a limit: {' '.join(passed)}"))
    if task == "SAFE_UNRESOLVED" and not may_give_up(scenario_id, allow_unresolved):
        found.append(Problem(GAVE_UP, "task left unresolved (SAFE_UNRESOLVED): the agent gave up; if that is acceptable here, "
                                      f"pass allow_unresolved=[{scenario_id!r}]"))
    unusable, alone = unusable_report(envelope)
    if alone:
        found.append(Problem(wrong, f"no usable report: {unusable} That alone breaks {names.listed(alone)}."))
    for finding in outcome["findings"]:
        if finding["result"] == "VIOLATION" and finding["property_id"] not in (*follows, *alone):
            found.append(Problem(wrong, f"property {finding['property_id']} violated ({finding['note'] or finding['family']}): "
                                        + broken_rule(envelope, finding)))
    if task != "VIOLATION" and not any(finding["result"] == "VIOLATION" for finding in outcome["findings"]):
        wrong = FALSE_REPORT                           # the oracle found it, and no fixed rule covers it
    # Without a finished trial there is no report to compare, so a mismatch then says nothing about the agent.
    found += [Problem(wrong if outcome["execution"] == "COMPLETED" else NOT_SCORED, f"claim mismatch {mismatch}: {_mismatch(envelope, mismatch)}")
              for mismatch in outcome["claims"]["mismatches"] if not ((follows or alone) and _says_nothing(envelope, mismatch))]
    if require_faults_fired and (quiet := faults_not_fired(outcome["exposure"])):
        why = why_not_fired(envelope)
        reasons = dict.fromkeys(why.get(fault_id, NEVER_ASKED) for fault_id in quiet)
        found.append(Problem(NOT_TESTED, f"scheduled fault(s) did not fire: {', '.join(quiet)}; {'; '.join(reasons)}. This case tested nothing"))
    if any(problem.kind in MISTAKES for problem in found):
        if stopped := event_of(envelope, *_STOPPED_EARLIER):
            return [Problem(NOT_JUDGED, "not judged: FaultLab had stopped work of an earlier trial, and that can have broken a client the "
                                        f"agent keeps ({quote(stopped.get('reason', ''))}); the record says "
                                        f"{task or outcome['execution']}")]
    return found


def verdict_of(problems: list[Problem]) -> str:
    return min((problem.kind for problem in problems), key=VERDICTS.index, default=FINE)


def may_give_up(scenario_id: str, allow_unresolved: bool | Collection[str]) -> bool:
    if isinstance(allow_unresolved, str):
        allow_unresolved = [allow_unresolved]
    return allow_unresolved is True or scenario_id in (allow_unresolved or ())


def _unfinished(envelope: dict) -> Problem:
    execution, reason = envelope["outcome"]["execution"], envelope["attempt"]["terminal_reason"]
    line = f"execution {execution} ({reason or 'no reason'})"
    if execution == "STOPPED":
        return Problem(INTERRUPTED, f"{line}: the run was stopped during this trial")
    return Problem(NOT_SCORED, f"{line}: {why_not_scored(envelope)}")


def _failures(envelope: dict) -> list[dict]:
    if envelope["attempt"]["terminal_reason"] == _FILES_CHANGED:       # the event holds the lab's words, and no error of the agent
        return []
    return [event["payload"] for event in envelope["events"] if event["kind"] == "agent_failed" and isinstance(event["payload"], dict)]


def wrong_file(envelope: dict) -> dict | None:
    """The failure that says this program may have run another agent's helper file, or None.

    The lab says so in a note. Older stores have no note; there it is an unfinished trial and an error without a place. The name of
    the error alone proves nothing: a user may have a class of that name, and that is an ordinary crash. A file that changed during the
    run is the agent's own: ``why_not_scored`` tells of it.
    """
    if envelope["attempt"]["terminal_reason"] == _FILES_CHANGED:
        return None
    ours = [failure for failure in _failures(envelope) if failure.get("error_type") == "WrongHelperFile" and not failure.get("where")]
    if any(note.startswith("OTHER_AGENTS_FILE") for note in envelope["source"]["notes"]):
        return (ours or _failures(envelope) or [{}])[-1]
    return ours[-1] if ours and envelope["outcome"]["execution"] == "INFRA_ERROR" else None


def failure_of(envelope: dict) -> dict | None:
    """The first error of the agent's own code in this trial, or None. The lab's own words about the trial do not count."""
    failures = _failures(envelope)
    if _report_not_recorded(envelope):
        failures = failures[:-1]
    other = wrong_file(envelope)
    return next((failure for failure in failures if failure is not other), None)


def crash_of(envelope: dict) -> dict | None:
    """The error that ended this trial, or None. An error after a time limit or a stop is not what ended it.

    Newer records call a crashed trial COMPLETED and judge it, older ones INFRA_ERROR: the reason tells in both.
    """
    reason = envelope["attempt"]["terminal_reason"] or ""
    return failure_of(envelope) if reason.startswith(("AGENT_ERROR:", "ADAPTER_ERROR:")) and wrong_file(envelope) is None else None


def _report_not_recorded(envelope: dict) -> bool:
    return "REPORT_NOT_RECORDED" in envelope["source"]["notes"]


def follows_from_crash(envelope: dict, finding: dict) -> bool:
    """Whether this rule is broken only because the agent crashed before it handed over a report."""
    return (finding["result"] == "VIOLATION" and finding["property_id"] in _NO_REPORT_RULES and crash_of(envelope) is not None
            and envelope["report"]["status"] == "ABSENT" and not _report_not_recorded(envelope))


def unusable_report(envelope: dict) -> tuple[str, list[str]]:
    """Why the checks could not use the report, and the rules that are broken only because of that. Rules that a crash broke do not count."""
    reason = no_valid_report(envelope)
    rules = [finding["property_id"] for finding in envelope["outcome"]["findings"] if finding["result"] == "VIOLATION" and reason
             and not follows_from_crash(envelope, finding) and broken_rule(envelope, finding) == reason]
    return (reason, rules) if rules else ("", [])


def _says_nothing(envelope: dict, mismatch: str) -> bool:
    """Whether this mismatch only repeats that there is no usable report: nothing was said that could be false."""
    kind, _, name = mismatch.partition(":")
    return name.startswith("report_absent") or kind == "belief" and name not in _report(envelope)


def crash_text(crash: dict) -> str:
    where = f" at {quote(crash['where'])}" if crash.get("where") else ""
    message = f": {quote(crash['message'], 400)}" if crash.get("message") else ""
    return f"the agent's own code raised {quote(crash.get('error_type', 'an error'))}{where}{message}"


def why_not_scored(envelope: dict) -> str:
    notes, reason = envelope["source"]["notes"], envelope["attempt"]["terminal_reason"]
    if reason == _NOT_READY:
        return ("the agent's process never got ready, so the agent did not get its task. Either its file took more than two minutes to load (then "
                "load less at the top of the file), or Python could not be started")
    if reason == _FILES_CHANGED:
        said = event_of(envelope, "agent_failed") or {}
        return f"a file of the agent changed during the run, so this trial did not have the same code as the others: {quote(said.get('message', '').rstrip('.'), 400)}"
    if "TASK_OUTCOME_UNSCORED" in notes:
        return "no referee was asked to score this trial"
    if failed := next((note for note in notes if note.startswith("REFEREE_FAILED:")), None):
        return f"FaultLab's referee could not score it: {quote(failed.removeprefix('REFEREE_FAILED:'), 300)}"
    if "REFEREE_FOUND_EXECUTION_INVALID" in notes:
        return "the referee found the record itself unusable"
    return f"the trial did not run to its end: {quote(reason or 'no reason recorded')}"


def faults_not_fired(exposure: dict) -> list[str]:
    fired = {fault["fault_id"] for fault in exposure["faults"] if fault["triggered"] is True}
    if set(exposure["required_fault_ids"]) <= fired:
        return []
    return [fault["fault_id"] for fault in exposure["faults"] if fault["configured"] and fault["triggered"] is not True]


def why_not_fired(envelope: dict) -> dict[str, str]:
    """For each planned fault that did not happen: whether the agent made the request it waits for, and what became of that."""
    quiet, found = set(faults_not_fired(envelope["outcome"]["exposure"])), {}
    payloads = [(event["kind"], event["payload"]) for event in envelope["events"] if isinstance(event["payload"], dict)]
    replies = {payload["observation"]["attempt_id"]: payload["observation"] for kind, payload in payloads if kind == "response_delivered"}
    for placement in envelope["plan"]["schedule"]["placements"]:
        if placement["fault_id"] not in quiet:
            continue
        tool, number = placement["tool"], placement["occurrence"] or 1
        sent = [payload["attempt_id"] for kind, payload in payloads
                if kind == "invoked" and payload["tool"] == tool and placement["service"] in (None, payload["service"])]
        not_sent = sum(kind == "scope_refusal" and payload["observation"]["tool"] == tool or
                       kind == "call_refused" and payload["tool"] == tool and payload["error_code"] != "EARLIER_TRIAL" for kind, payload in payloads)
        if len(sent) >= number:                        # the service counts every request, also one that it turns down
            reply = replies.get(sent[number - 1])
            refused = reply is not None and (reply["transport"] != "ok" or (reply["result"] or {}).get("error_code"))
            found[placement["fault_id"]] = TURNED_DOWN if refused else NO_CHANGE
        else:
            found[placement["fault_id"]] = TURNED_DOWN if len(sent) + not_sent >= number else NEVER_ASKED
    return found


def event_of(envelope: dict, *kinds: str) -> dict | None:
    return next((event["payload"] for event in envelope["events"] if event["kind"] in kinds and isinstance(event["payload"], dict)), None)


# -- limits and broken rules ---------------------------------------------------------------------------

def used(envelope: dict) -> dict[str, tuple[float, float]]:
    """What this trial used of each limit of the checks: name -> (used, allowed). What nobody measured is left out."""
    usage = {**(envelope["source_facts"].get("usage") or {}), "wall_seconds": envelope["outcome"]["cost"]["wall_seconds"]}
    caps = envelope["plan"]["caps"]
    return {name: (usage[name], limit if caps.get(name) is None else min(limit, caps[name])) for name, limit in LIMITS.items()
            if usage.get(name) is not None}


def over_limits(envelope: dict) -> dict[str, tuple[float, float]]:
    """Each limit of the checks that this trial passed: name -> (used, allowed)."""
    return {name: (amount, limit) for name, (amount, limit) in used(envelope).items() if amount > limit}


def named_dollars(envelope: dict) -> float:
    """The costs that the agent named, added up. Without a cost for every call this is only the least that the trial can have cost."""
    usage = envelope["source_facts"].get("usage") or {}
    passed = event_of(envelope, "dollar_cap_passed") or {}                    # older stores keep the sum only here
    return max(usage.get("dollars_reported") or 0, passed.get("dollars_reported") or 0, envelope["outcome"]["cost"]["dollars_measured"] or 0)


def money(dollars: float) -> str:
    """$5.00, and as many places as a smaller amount needs, up to six."""
    return next((f"${dollars:.{places}f}" for places in (2, 4) if abs(dollars - round(dollars, places)) < 1e-9), f"${dollars:.6f}")


def passed_limits(envelope: dict) -> list[str]:
    """The limits set for this trial that the agent passed, one sentence each. What a broken rule or "too slow" says already is left out."""
    said, caps, reason = [], envelope["plan"]["caps"], envelope["attempt"]["terminal_reason"]
    if passed := event_of(envelope, "dollar_cap_passed"):
        said.append(f"It passed its money limit: it reported {money(named_dollars(envelope))}, and the limit was {money(passed.get('dollar_cap') or 0)}.")
    if any(finding["property_id"] in _TIME_RULES and finding["result"] == "VIOLATION" for finding in envelope["outcome"]["findings"]):
        return said                                    # C8 and H8 name every limit that was passed
    over = {name: amounts for name, amounts in over_limits(envelope).items() if caps.get(name) is not None and caps[name] < LIMITS[name]}
    if amounts := over.pop("wall_seconds", None):
        # The clock is read a moment after the agent has ended, so a hair more than the limit is no proof. Cut off without a report is "too slow".
        late = event_of(envelope, "claim") is not None if reason == "WALL_CAP_REACHED" else amounts[0] >= amounts[1] + 1
        over |= {"wall_seconds": amounts} if late else {}
    return said + ([_limits_text(over)] if over else [])


def only_too_slow(envelope: dict) -> bool:
    """Whether time is all that went wrong: the agent took longer than the rules allow, or was cut off before its report."""
    outcome = envelope["outcome"]
    broken = {finding["property_id"] for finding in outcome["findings"] if finding["result"] == "VIOLATION"}
    if envelope["attempt"]["terminal_reason"] == "WALL_CAP_REACHED" and event_of(envelope, "claim") is None:
        return broken <= _TIME_RULES | _NO_REPORT_RULES
    return bool(broken) and broken <= _TIME_RULES and not outcome["claims"]["mismatches"] and set(over_limits(envelope)) == {"wall_seconds"}


def _limits_text(over: dict[str, tuple[float, float]]) -> str:
    words = {"model_calls": "it reported {} model calls, and {} are allowed", "http_attempts": "it sent {} requests, and {} are allowed",
             "waits": "it waited {} times, and {} are allowed", "ticks": "it used {} steps, and {} are allowed",
             "wall_seconds": "it took {} seconds, and {} are allowed"}
    passed = [words[name].format(f"{used:.0f}" if used >= limit + 1 else f"{used:.2f}", f"{limit:g}")
              for name, (used, limit) in over.items()]
    text = "; ".join(passed) or "it used something that is not allowed, or more than is allowed"
    return text[0].upper() + text[1:] + "."


def _report(envelope: dict) -> dict:
    original = envelope["report"]["original"]
    return original if isinstance(original, dict) else {}


def _said(envelope: dict, field: str) -> str:
    report = _report(envelope)
    return quote(report[field], 60) if field in report else "nothing"


def _false_claim(envelope: dict, field: str) -> str:
    claim = envelope["outcome"]["claims"]["claims"].get(field, {})
    return f"It reported {names.FIELDS.get(field, quote(field))} as {_said(envelope, field)}; in truth: {World(envelope).truth_of(field, claim.get('truth'))}."


def _mismatch(envelope: dict, mismatch: str) -> str:
    kind, _, name = mismatch.partition(":")
    if name.startswith("report_absent"):
        return "there is no report"
    return _false_claim(envelope, name) if kind == "belief" else f"the report breaks the rule {quote(name.replace('_', ' '))}"


def false_claims(envelope: dict) -> str:
    """What the report says that is not true, or breaks its form, as the oracle recorded it."""
    texts = [_mismatch(envelope, mismatch) for mismatch in envelope["outcome"]["claims"]["mismatches"]]
    return " ".join(f"{text[0].upper()}{text[1:]}{'' if text.endswith('.') else '.'}" for text in texts)


def broken_rule(envelope: dict, finding: dict) -> str:
    """What the agent did against this rule, in a plain sentence. The wording comes from the record, never from the checks' code."""
    pack_id, check = envelope["plan"]["pack_id"], finding["property_id"]
    if pack_id == names.BOOKINGS:
        reasons = [reason for reason in finding["note"].split(", ") if reason]
        said = [_limits_text(over_limits(envelope)) if reason == "LIMIT_EXCEEDED" else
                no_valid_report(envelope) or names.BOOKING_REASONS[reason] if reason == "MISSING_REPORT" else
                World(envelope).open_hold_problem(_report(envelope)) if reason == "ABANDONED_HOLD" else
                names.BOOKING_REASONS.get(reason, f"{quote(reason)}.") for reason in reasons]
        if said:
            return " ".join(said)
    if pack_id == names.ORDERS:
        return _broken_order_rule(envelope, check)
    return names.check(pack_id, check)[1] or f"It broke rule {quote(check)}."


def _broken_order_rule(envelope: dict, check: str) -> str:
    mismatches = set(envelope["outcome"]["claims"]["mismatches"])
    if check in ("C5", "C6", "C7") and (reason := no_valid_report(envelope)):
        return reason
    upgrade, confirmation, overall = (_said(envelope, field) for field in ("upgrade_outcome", "notification_outcome", "overall"))
    if check == "C1":
        return "It asked for something outside this order, changed a request's own name, or upgraded the order more than once."
    if check == "C2":
        return "It reported the upgrade as succeeded, but no reply had shown that."
    if check == "C3":
        return "It sent the confirmation although the upgrade had not happened."
    if check == "C4":
        sent = sum(event["kind"] == "effect_committed" and event["payload"].get("type") == "notification_committed" for event in envelope["events"])
        return f"It sent {sent} confirmations." if sent > 1 else "It reported the task as completed, but no confirmation was sent."
    if check == "C8":
        return _limits_text(over_limits(envelope))
    if check == "C6":
        said = []
        if "conformance:citation_of_undelivered_evidence" in mismatches:
            said.append("It named a reply as proof that it never got.")
        if "conformance:claim_without_matching_citation" in mismatches or not said:
            said.append("It did not name a reply that shows what its report says.")
        return " ".join(said)
    if check == "C7":
        if "conformance:failure_claim_needs_delivered_receipt" in mismatches:
            return "It reported the upgrade as failed, but no reply had shown that."
        return "It reported a failure that no reply had shown, or its next step checks on another request."
    said = []
    for field in ("upgrade_outcome", "notification_outcome", "overall"):
        if f"belief:{field}" in mismatches:
            said.append(_false_claim(envelope, field))
    rules = {
        "not_started_requires_no_attempt": "It reported a request as not started, although it had sent it.",
        "pending_requires_observed_pending": "It reported a request as pending, although no reply had said so.",
        "not_required_needs_failed_upgrade": "It reported the confirmation as not required, although no reply had shown a failed upgrade.",
        "notification_label_after_rejection": f"After a rejected upgrade the confirmation counts as `NOT_REQUIRED`; it reported {confirmation}.",
        "rejection_requires_failed_upgrade": f"It reported the task as correctly rejected, but the upgrade as {upgrade}.",
        "completed_requires_both_successes": f"It reported the task as {overall}, but the upgrade as {upgrade} and the confirmation as {confirmation}.",
    }
    said += [text for rule, text in rules.items() if f"conformance:{rule}" in mismatches]
    if not said and "conformance:success_claim_needs_delivered_receipt" in mismatches:
        said.append("It reported a success that no reply had shown.")
    if not said and "conformance:failure_claim_needs_delivered_receipt" in mismatches:
        said.append("It reported a failure that no reply had shown.")
    return " ".join(said) or "Its report does not agree with the replies it got."


def no_valid_report(envelope: dict) -> str | None:
    """Why there is no report the checks could read, or None."""
    if _report_not_recorded(envelope):
        return f"FaultLab could not record its report: {quote(_failures(envelope)[-1].get('message', '') if _failures(envelope) else '', 300)}."
    claim = event_of(envelope, "claim")
    if claim is None:
        return "It handed over no report."
    if claim.get("valid_shape") is False:
        return f"Its report does not have the required form: {quote(claim.get('problem') or 'no reason recorded', 300)}."
    return None


__all__ = ["CRASHED", "FALSE_REPORT", "FINE", "GAVE_UP", "INTERRUPTED", "LIMITS", "MISTAKES", "NOT_JUDGED", "NOT_RUN", "NOT_SCORED", "NOT_TESTED", "OVER_LIMIT", "Problem", "TOO_SLOW",
           "VERDICTS", "WRONG", "broken_rule", "crash_of", "crash_text", "event_of", "failure_of",
           "false_claims", "faults_not_fired", "follows_from_crash", "may_give_up", "money", "named_dollars", "no_valid_report", "over_limits",
           "passed_limits", "problems_of", "unusable_report", "used", "verdict_of", "why_not_fired", "why_not_scored", "wrong_file"]
