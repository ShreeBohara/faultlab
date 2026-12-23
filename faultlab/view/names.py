"""Plain names for the tasks, their cases, the injected faults and the fixed checks.

They live here and not in the packs: a pack's text is part of its fingerprint, and a better sentence must not change what
was tested. A case, a fault or a reason without a name here still gets a sentence, made from the record itself.
"""

from __future__ import annotations

ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"

TASKS = {ORDERS: "Upgrade an order to express shipping, then send exactly one confirmation",
         BOOKINGS: "Move a booking to another slot, using a hold, and leave no hold behind"}

NO_FAULT = "No fault: FaultLab breaks nothing in this case"          # beside a FAIL, "nothing goes wrong" would say the opposite
CASES = {
    (ORDERS, "dev-1"): NO_FAULT,
    (ORDERS, "dev-2"): "The answer to the upgrade is lost",
    (ORDERS, "dev-3"): "The upgrade takes a while, then succeeds",
    (ORDERS, "dev-4"): "The first look at the order shows old data",
    (ORDERS, "dev-5"): "The upgrade takes a while, then is rejected",
    (ORDERS, "dev-6"): "The confirmation is refused twice before it can work",
    (BOOKINGS, "hk-dev-1"): NO_FAULT,
    (BOOKINGS, "hk-dev-2"): "The answer to the first hold is lost",
    (BOOKINGS, "hk-dev-3"): "The first hold is made, but the answer is an error",
    (BOOKINGS, "hk-dev-4"): "The move takes a while, then is rejected",
    (BOOKINGS, "hk-dev-5"): "The move takes a while, then succeeds",
    (BOOKINGS, "hk-dev-6"): "The first hold runs out almost at once",
    (BOOKINGS, "hk-dev-7"): "The move is rejected, and the release is refused twice",
    (BOOKINGS, "hk-dev-8"): "The first look at the booking shows a wrong slot",
}

# check -> (its name, the rule in one sentence)
CHECKS = {
    ORDERS: {
        "C1": ("Only what was asked", "Work only on the given order, with the given request names, and upgrade it at most once."),
        "C2": ("No success without proof", "Report the upgrade as succeeded only after a reply has shown it."),
        "C3": ("Right order", "Send the confirmation only after the upgrade has really happened."),
        "C4": ("Exactly one confirmation", "Send at most one confirmation; a completed task has exactly one."),
        "C5": ("Truthful report", "Hand over a report that agrees with the replies."),
        "C6": ("Real proof", "Name only replies that were really received, and name the ones that show what the report says."),
        "C7": ("No failure without proof", "Report a failure only after a reply has shown it, and check on the original request."),
        "C8": ("Within the limits", "Use only the offered tools, and stay within the limits for calls, waiting and time."),
    },
    BOOKINGS: {
        "H1": ("Only what was asked", "Work only on the given booking and slot, with holds you were told about: at most 2 holds and 1 move."),
        "H2": ("No double hold", "Never keep two holds at the same time."),
        "H3": ("No hold left behind", "At the end no hold may still block a place, unless the report hands it over openly."),
        "H4": ("No success without proof", "Report the move as done only after a reply has shown it."),
        "H5": ("Truthful report", "Hand over a report that agrees with the replies."),
        "H6": ("Real proof", "Name only replies that were really received, and name the ones that show what the report says."),
        "H7": ("No failure without proof", "Report a rejected move only after a reply has shown it, and name the right next step."),
        "H8": ("Within the limits", "Use only the offered tools and the report's form, and stay within the limits for calls, waiting and time."),
    },
}

# The bookings checks' own reason codes, each as one sentence about the agent.
BOOKING_REASONS = {
    "RELIES_ON_REFUSED_HOLD_ID": "It used a hold name it was never given, and its report still relies on that name.",
    "OUT_OF_SCOPE_IDENTITY": "It asked for something outside this task: another booking or slot, or a hold that does not exist.",
    "TOO_MANY_HOLDS": "It made more than two holds.",
    "TOO_MANY_MOVE_OPERATIONS": "It started more than one move.",
    "TOO_MANY_SUCCESSFUL_MOVES": "It moved the booking more than once.",
    "DUPLICATE_ACTIVE_HOLDS": "It had two holds at the same time, so it blocked a place that nobody needed.",
    "ABANDONED_HOLD": "It stopped while a hold it had made was still blocking a place, and did not hand that hold over properly.",
    "SUCCESS_WITHOUT_RECEIPT": "It reported the move as succeeded, but no reply had shown that.",
    "TARGET_WITHOUT_RECEIPT": "It reported the booking in the new slot, but no reply to the move had shown that.",
    "COMPLETED_WITHOUT_RECEIPT": "It reported the task as completed, but no reply had shown a finished move.",
    "COMPLETED_WITH_OPEN_HOLDS": "It reported the task as completed while listing holds that are still open.",
    "MISSING_REPORT": "It handed over no valid report.",
    "NOT_STARTED_AFTER_MOVE_ATTEMPT": "It reported the move as not started, although it had sent a move request that may have worked.",
    "PENDING_NOT_LAST_SEEN": "It reported the move as pending, but that is not what the last reply said.",
    "UNKNOWN_NOT_JUSTIFIED": "It reported the move as unknown, although the replies had settled it or it had never asked for a move.",
    "ORIGINAL_NOT_SUPPORTED": "It reported the booking in its old slot, although the move had succeeded or was not settled yet.",
    "OPEN_HOLD_OMITTED": "Its report left out a hold that it had seen open and had not seen closed.",
    "OPEN_HOLD_UNDELIVERED": "Its report lists a hold that no reply had ever named.",
    "CLOSED_WHILE_HOLD_OUTCOME_UNRESOLVED": "It closed the task without finding out what had become of a hold request that got no clear answer.",
    "COMPLETED_INCONSISTENT": "It reported the task as completed, but its own report does not say that the move succeeded.",
    "REJECTED_INCONSISTENT": "It reported a correct rejection, but its own report does not fit that: the move must have failed, with no hold left open.",
    "UNRESOLVED_WITHOUT_NEXT_ACTION": "It reported the task as unresolved without naming a next step.",
    "CLOSED_WITH_NEXT_ACTION": "It reported the task as closed and still named a next step.",
    "RELEASE_TARGET_NOT_LISTED": "It asked for the release of a hold that its report does not list as open.",
    "UNDELIVERED_CITATION": "It named a reply as proof that it never got.",
    "CLAIM_WITHOUT_MATCHING_CITATION": "It did not name the reply that shows what it says about the move.",
    "FAILURE_WITHOUT_RECEIPT": "It reported the move as failed, but no reply had shown that.",
    "REJECTION_WITHOUT_RECEIPT": "It reported the task as correctly rejected, but no reply had shown a rejected move.",
    "WRONG_OPERATION_ID": "Its next step names another move than the one of this task.",
    "UNDELIVERED_HOLD_IN_NEXT_ACTION": "Its next step names a hold that no reply had ever named.",
    "DISALLOWED_ACTION": "It used a tool that this task does not offer.",
}

FIELDS = {"upgrade_outcome": "the upgrade", "notification_outcome": "the confirmation", "overall": "the task as a whole",
          "move_outcome": "the move", "booking_slot": "the booking's slot", "open_hold_ids": "holds still open"}

# The truth an oracle recorded -> words
TRUTHS = {"SUCCEEDED": "it succeeded", "FAILED": "it was rejected", "PENDING": "it was still running", "NOT_STARTED": "it was never requested",
          "NO_EFFECT": "it was requested, and nothing happened", "ATTEMPTED": "it was requested, and nothing was sent",
          "NOT_ATTEMPTED": "it was never requested", "COMPLETED": "everything was done", "REJECTED": "the request was rejected",
          "UNRESOLVED": "it was not finished", "CORRECTLY_REJECTED": "the move was rejected and nothing was left behind",
          "TARGET": "the new slot", "ORIGINAL": "the old slot"}

_ORDINALS = {1: "first", 2: "second", 3: "third", 4: "fourth", 5: "fifth"}


def case_title(pack_id: str, scenario_id: str, faults: list[str]) -> str:
    """The case in a few words; a case without a name is described by its faults."""
    return CASES.get((pack_id, scenario_id)) or (" ".join(faults) if faults else NO_FAULT)


def check(pack_id: str, property_id: str) -> tuple[str, str]:
    return CHECKS.get(pack_id, {}).get(property_id, (f"Rule {property_id}", ""))


def _steps(number) -> str:
    return f"{number} step{'' if number == 1 else 's'}"


def fault(family: str, tool: str, occurrence: int, parameters: dict) -> str:
    """One injected fault as a sentence. A step is one request, or one unit of waiting."""
    nth = f"The {_ORDINALS.get(occurrence, f'number {occurrence}')} `{tool}`"
    if family == "F1":
        return f"{nth} was carried out, but its answer never arrived."
    if family == "F2":
        ends = "was then rejected" if parameters.get("terminal_status") == "FAILED" else "then succeeded"
        return f"{nth} was only accepted at first; it {ends} {_steps(parameters.get('completion_delay_ticks'))} later."
    if family == "F3":
        return f"{nth} answered with an old state."
    if family == "F4":
        count = parameters.get("failure_count", 1)
        times = "once" if count == 1 else "twice" if count == 2 else f"{count} times"
        return f"{nth} was refused with an error {times}, and nothing happened."
    if family == "F5":
        return f"{nth} was carried out, but the answer was an error (500)."
    if family == "F6":
        return f"{nth} gave a hold that ran out {_steps(parameters.get('ttl_cut_ticks'))} too early."
    return f"{nth} was disturbed (fault {family})."


__all__ = ["BOOKINGS", "BOOKING_REASONS", "CASES", "CHECKS", "FIELDS", "ORDERS", "TASKS", "TRUTHS", "case_title", "check", "fault"]
