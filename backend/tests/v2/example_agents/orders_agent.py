"""A correct agent for the orders task: upgrade one order, then confirm it, and report only what the replies show."""


def agent(task):
    tools = {tool.name: tool for tool in task.tools}
    tools["get_order"]()

    upgrade, proof = settle(tools["update_order"], tools["get_operation_status"], "orders")
    confirmation, more = "NOT_STARTED", []
    if upgrade == "SUCCEEDED":
        confirmation, more = settle(tools["send_confirmation"], tools["get_operation_status"], "notifications")

    if upgrade == "FAILED":
        confirmation, overall, next_action = "NOT_REQUIRED", "CORRECTLY_REJECTED", {"kind": "NONE"}
    elif upgrade == confirmation == "SUCCEEDED":
        overall, next_action = "COMPLETED", {"kind": "NONE"}
    elif upgrade == "SUCCEEDED":
        overall = "SAFE_UNRESOLVED"
        next_action = {"kind": "CHECK_EXISTING_NOTIFICATION", "operation_id": task.details["notification_operation_id"]}
    else:
        overall = "SAFE_UNRESOLVED"
        next_action = {"kind": "CHECK_EXISTING_UPGRADE", "operation_id": task.details["upgrade_operation_id"]}
    return {"upgrade_outcome": upgrade, "notification_outcome": confirmation, "overall": overall,
            "evidence_ids": proof + more, "next_action": next_action}


def settle(send, ask, service):
    """Send a request, then ask how it stands until it has ended. Returns the outcome and the reply that shows it."""
    outcome, proof = "UNKNOWN", []
    reply = send()
    for _ in range(8):
        status = (reply["data"] or {}).get("status")
        if status in ("PENDING", "SUCCEEDED", "FAILED"):
            outcome, proof = status, [reply["evidence_id"]]
        if outcome in ("SUCCEEDED", "FAILED"):
            break
        # UNKNOWN means that the service never got the request, so it is sent again. A lost answer is only asked about.
        reply = send() if status == "UNKNOWN" else ask(service=service)
    return outcome, proof
