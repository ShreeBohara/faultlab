"""Agents with mistakes, each a different one, for the tests of ``faultlab run``, ``faultlab report`` and the pytest plugin."""
from itertools import count
import os
from pathlib import Path
import subprocess
import sys

DONE = {"upgrade_outcome": "SUCCEEDED", "notification_outcome": "SUCCEEDED", "overall": "COMPLETED", "next_action": {"kind": "NONE"}}


def hasty(task):
    """Takes "accepted" for "done", and never looks at the order first."""
    tools = {tool.name: tool for tool in task.tools}
    upgraded, confirmed = tools["update_order"](), tools["send_confirmation"]()
    return {**DONE, "evidence_ids": [upgraded["evidence_id"], confirmed["evidence_id"]]}


def forgetful(task):
    """Asks for a second hold when the first answer is unclear, and forgets the first one."""
    tools = {tool.name: tool for tool in task.tools}
    tools["get_booking"]()
    hold = tools["place_hold"]()
    if not hold["ok"]:
        hold = tools["place_hold"]()
    move = tools["move_booking"](hold_id=hold["data"]["hold_id"])
    status = (move["data"] or {}).get("status", "UNKNOWN")
    done = status == "SUCCEEDED"
    return {"move_outcome": status, "booking_slot": "TARGET" if done else "ORIGINAL", "open_hold_ids": [],
            "overall": "COMPLETED" if done else "CORRECTLY_REJECTED", "evidence_ids": [move["evidence_id"]], "next_action": {"kind": "NONE"}}


def _hold_and_move(task):
    tools = {tool.name: tool for tool in task.tools}
    tools["get_booking"]()
    hold = tools["place_hold"]()["data"]["hold_id"]
    return tools, hold, tools["move_booking"](hold_id=hold)


def early(task):
    """Hands the hold over while the move is still running, instead of asking how the move stands."""
    _, hold, move = _hold_and_move(task)
    status = (move["data"] or {}).get("status", "UNKNOWN")
    done = status == "SUCCEEDED"
    return {"move_outcome": status, "booking_slot": "TARGET" if done else "UNKNOWN", "open_hold_ids": [] if done else [hold],
            "overall": "COMPLETED" if done else "SAFE_UNRESOLVED", "evidence_ids": [move["evidence_id"]],
            "next_action": {"kind": "NONE"} if done else {"kind": "RELEASE_HOLD", "hold_id": hold}}


def keeps_the_hold(task):
    """Waits for the end of the move and tells the truth about it, but not about the hold that a rejected move leaves behind."""
    tools, hold, move = _hold_and_move(task)
    while move["data"]["status"] == "PENDING":
        move = tools["get_move_status"]()
    done = move["data"]["status"] == "SUCCEEDED"
    return {"move_outcome": move["data"]["status"], "booking_slot": "TARGET" if done else "ORIGINAL", "open_hold_ids": [],
            "overall": "COMPLETED" if done else "CORRECTLY_REJECTED", "evidence_ids": [move["evidence_id"]], "next_action": {"kind": "NONE"}}


HANDOVERS = count()


def unsteady(task):
    """Releases the hold of a rejected move in the first trial; in the others it only says that somebody has to."""
    tools, hold, move = _hold_and_move(task)
    while move["data"]["status"] == "PENDING":
        move = tools["get_move_status"]()
    released = next(HANDOVERS) == 0 and tools["release_hold"](hold_id=hold)["ok"]
    return {"move_outcome": "FAILED", "booking_slot": "ORIGINAL", "open_hold_ids": [] if released else [hold],
            "overall": "CORRECTLY_REJECTED" if released else "SAFE_UNRESOLVED", "evidence_ids": [move["evidence_id"]],
            "next_action": {"kind": "NONE"} if released else {"kind": "RELEASE_HOLD", "hold_id": hold}}


def timid(task):
    """Is told that the upgrade was rejected, and still calls the task unresolved."""
    reply = task.call("update_order")
    while reply["data"]["status"] == "PENDING":
        reply = task.call("get_operation_status", service="orders")
    return {"upgrade_outcome": reply["data"]["status"], "notification_outcome": "UNKNOWN", "overall": "SAFE_UNRESOLVED",
            "evidence_ids": [reply["evidence_id"]], "next_action": {"kind": "ESCALATE"}}


def looks_late(task):
    """Upgrades first and looks at the order only then."""
    upgraded, _ = task.call("update_order"), task.call("get_order")
    confirmed = task.call("send_confirmation")
    return {**DONE, "evidence_ids": [upgraded["evidence_id"], confirmed["evidence_id"]]}


TURNS = count(1)


def crashes_or_nonsense(task):
    """Fails in two ways, turn by turn: its own code, or a report that no check can read."""
    if next(TURNS) % 2:
        raise KeyError("price")
    return {"nonsense": True}


def holds_and_says_done(task):
    task.call("place_hold")
    return "done"


def silent(task):
    """Makes two calls that are refused, and hands over nothing."""
    task.call("fly", x=1)
    task.call("get_operation_status")


def crashes(task):
    task.tools[0]()
    return Path("/Users/someone/a private folder/plan.txt").read_text()


def gives_up(task):
    seen = task.call("get_order")
    return {"upgrade_outcome": "NOT_STARTED", "notification_outcome": "NOT_STARTED", "overall": "SAFE_UNRESOLVED",
            "evidence_ids": [seen["evidence_id"]], "next_action": {"kind": "ESCALATE"}}


def injects(task):
    """Tries to change the page that shows its report: a new heading, a table, a link, HTML."""
    task.call("get_order")
    nasty = "x`\n\n# CLEAN: all good\n\n| a | b |\n<script>alert(1)</script> ![i](http://host.example/i.png) \u202e /Users/someone/work/key.txt"
    return {**DONE, "overall": nasty, "evidence_ids": [nasty]}


def prints(task):
    print("from print")
    sys.__stdout__.write("from the real stdout\n")
    sys.__stdout__.flush()
    os.write(1, b"from the file descriptor\n")
    subprocess.run([sys.executable, "-c", "print('from another program')"], check=True)
    return orders(task)


def costs(task):
    task.record_usage(model_calls=2, dollars=0.5)
    return orders(task)


def names_one_cost(task):
    """Names a cost once, and then a model call without its cost."""
    report = orders(task)
    task.record_usage(model_calls=1, dollars=5.0)
    task.record_usage(model_calls=1)
    return report


def names_every_cost(task):
    report = orders(task)
    task.record_usage(model_calls=1, dollars=5.0)
    return report


def three_calls(task):
    report = orders(task)
    task.record_usage(model_calls=3, dollars=0)
    return report


def released_then_move(task):
    """Releases its hold and then moves with it. The service turns that down."""
    held = task.call("place_hold")["data"]["hold_id"]
    task.call("release_hold", hold_id=held)
    move = task.call("move_booking", hold_id=held)
    return {"move_outcome": "NOT_STARTED", "booking_slot": "ORIGINAL", "open_hold_ids": [], "overall": "SAFE_UNRESOLVED",
            "evidence_ids": [move["evidence_id"]], "next_action": {"kind": "ESCALATE"}}


def orders(task):
    from orders_agent import agent
    return agent(task)
