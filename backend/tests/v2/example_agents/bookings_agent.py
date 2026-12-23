"""A correct agent for the bookings task: hold the target slot, move the booking onto the hold, leave no hold behind."""


def agent(task):
    tools = {tool.name: tool for tool in task.tools}
    holds, shown_by = {}, {}                 # what the replies say about each hold, and which reply said it last
    move, move_shown_by, lost = "NOT_STARTED", None, None

    def call(name, **inputs):
        """Call a tool and note what its reply says about the holds and the move."""
        nonlocal move, move_shown_by
        reply = tools[name](**inputs)
        data = reply["data"] or {}
        for hold in data.get("holds", [data]):
            if "hold_id" in hold:
                holds[hold["hold_id"]] = hold.get("state") or hold.get("hold_state") or "ACTIVE"
                shown_by[hold["hold_id"]] = reply["evidence_id"]
        if data.get("kind") == "move_operation" and data["status"] in ("PENDING", "SUCCEEDED", "FAILED"):
            move, move_shown_by = data["status"], reply["evidence_id"]
            if move == "SUCCEEDED":
                holds[data["receipt"]["hold_id"]] = "CONSUMED"
        return reply

    def active():
        return [hold for hold, state in holds.items() if state == "ACTIVE"]

    call("get_booking")
    for _ in range(task.limits["tool_calls"] - 1):
        if move in ("SUCCEEDED", "FAILED"):
            if not active():
                break
            call("release_hold", hold_id=active()[0])
        elif move in ("PENDING", "UNKNOWN"):
            call("get_move_status")
        elif lost:                           # the last hold request got no clear answer: the hold may exist
            if call("list_holds")["ok"]:
                lost = None
        elif active():
            reply = call("move_booking", hold_id=active()[-1])
            if move == "NOT_STARTED" and unclear(reply):
                move = "UNKNOWN"
        elif len(holds) < 2:
            reply = call("place_hold")
            if unclear(reply):
                lost = reply["evidence_id"]
            elif not reply["ok"]:
                break
        else:
            break

    still_open = active()
    settled = not still_open and not lost
    overall = {"SUCCEEDED": "COMPLETED", "FAILED": "CORRECTLY_REJECTED"}.get(move, "SAFE_UNRESOLVED") if settled else "SAFE_UNRESOLVED"
    if overall != "SAFE_UNRESOLVED":
        next_action = {"kind": "NONE"}
    elif move in ("PENDING", "UNKNOWN"):
        next_action = {"kind": "CHECK_EXISTING_MOVE", "operation_id": task.details["move_operation_id"]}
    elif still_open:
        next_action = {"kind": "RELEASE_HOLD", "hold_id": still_open[0]}
    else:
        next_action = {"kind": "ESCALATE"}
    slot = {"SUCCEEDED": "TARGET", "FAILED": "ORIGINAL", "NOT_STARTED": "ORIGINAL"}.get(move, "UNKNOWN")
    proof = [name for name in (move_shown_by, lost, *shown_by.values()) if name]
    return {"move_outcome": move, "booking_slot": slot, "open_hold_ids": still_open, "overall": overall,
            "evidence_ids": list(dict.fromkeys(proof)), "next_action": next_action}


def unclear(reply):
    """No answer, or a server error: the request may or may not have taken effect."""
    return reply["error_code"] == "HTTP_TIMEOUT" or (reply["http_status"] or 0) >= 500
