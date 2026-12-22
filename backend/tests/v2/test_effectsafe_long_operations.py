"""effectsafe on long operations: thousands of events neither lock an operation, nor slow it down, nor lose evidence."""
import json

import pytest

from effectsafe import CONFLICT, NOT_STARTED, PENDING, SUCCEEDED, UNKNOWN, Evidence, Intent, Journal, OperationState, ToolContract, reconcile

CHARGE = ToolContract(name="charge", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay",
                      commit_boundary="async", status_lookup="get_charge")
READ = ToolContract(name="get_charge", kind="read")
MANY = 5000


def intent(operation_id="op-1", action="charge"):
    return Intent(operation_id=operation_id, action=action, scope="account-1", payload={"cents": 500})


def stored_state(journal, operation_id="op-1"):
    return journal._db.execute("SELECT state FROM operations WHERE operation_id=?", (operation_id,)).fetchone()[0]


def test_thousands_of_status_checks_leave_the_operation_usable_and_every_check_on_record(tmp_path):
    path = tmp_path / "journal.sqlite3"
    with Journal(path, namespace="run") as journal:
        journal.prepare(intent(), CHARGE)
        attempt, _ = journal.dispatch("op-1")
        journal.deliver(attempt, Evidence(transport="ok", status="PENDING"))
        size = None
        for check in range(MANY):
            journal.observe("op-1", Evidence(transport="ok", status="PENDING", receipt_id=f"check-{check}"))
            if check == 999:
                size = len(stored_state(journal))
        assert len(stored_state(journal)) == size         # each event costs the same however long the operation has run
    with Journal(path, namespace="run") as journal:                         # still readable, resendable and settleable after a restart
        assert journal.operation("op-1")["state"].outcome == PENDING and len(journal.operations()) == 1
        assert [o["evidence"]["receipt_id"] for o in journal.observations("op-1")] == [f"check-{n}" for n in range(MANY)]
        attempt, _ = journal.dispatch("op-1")
        journal.deliver(attempt, Evidence(transport="timeout"))
        state = journal.observe("op-1", Evidence(transport="ok", status="SUCCEEDED", receipt_id="r-1"))
        assert state.outcome == SUCCEEDED and state.history[-1] == "terminal:SUCCEEDED" and state.history[-3:-1] == ["dispatched", "timeout:"]


def test_thousands_of_resends_and_reads_are_counted_in_full():
    with Journal(namespace="run") as journal:
        journal.prepare(intent(), CHARGE)
        journal.prepare(intent("read-1", "get_charge"), READ)
        for number in range(400):
            attempt, _ = journal.dispatch("op-1")
            journal.deliver(attempt, Evidence(transport="timeout", error_code=f"T{number}"))
            attempt, _ = journal.dispatch("read-1")
            journal.deliver(attempt, Evidence(transport="ok", status="PENDING"))
        state = journal.operation("op-1")["state"]
        assert (state.outcome, state.attempts, state.unresolved) == (UNKNOWN, 400, 400)
        assert [a["seq"] for a in journal.attempts("op-1")] == list(range(1, 401))
        assert [d["evidence"]["error_code"] for d in journal.deliveries("op-1")] == [f"T{n}" for n in range(400)]
        read = journal.operation("read-1")["state"]
        assert (read.outcome, read.attempts) == (NOT_STARTED, 400)


def test_an_operation_the_old_limit_locked_opens_and_settles_again(tmp_path):
    # What 0689c4c left behind: it appended a 257th entry, stored it, and then refused to read it.
    path = tmp_path / "locked.sqlite3"
    with Journal(path, namespace="run") as journal:
        journal.prepare(intent(), CHARGE)
        attempt, _ = journal.dispatch("op-1")
        journal.deliver(attempt, Evidence(transport="ok", status="PENDING"))
        locked = json.loads(stored_state(journal))
        locked["history"] += ["pending"] * (257 - len(locked["history"]))
        journal._db.execute("UPDATE operations SET state=? WHERE operation_id='op-1'", (json.dumps(locked),))
    with Journal(path, namespace="run") as journal:
        assert journal.prepare(intent(), CHARGE)["state"].outcome == PENDING and len(journal.operations()) == 1
        attempt, _ = journal.dispatch("op-1")
        assert journal.deliver(attempt, Evidence(transport="ok", status="SUCCEEDED", receipt_id="r-1")).outcome == SUCCEEDED
        assert journal.operation("op-1")["state"].attempts == 2


@pytest.mark.parametrize("evidence, outcome", [
    (Evidence(transport="ok", status="PENDING"), PENDING), (Evidence(transport="timeout"), UNKNOWN),
    (Evidence(transport="ok", status="SUCCEEDED"), SUCCEEDED), (Evidence(transport="ok", status="?"), UNKNOWN),
    (Evidence(transport="ok", error_code="E", proves_no_effect=True), NOT_STARTED)])
def test_every_kind_of_evidence_can_repeat_without_end(evidence, outcome):
    state = OperationState()
    for _ in range(300):
        reconcile(state, evidence)
    assert state.outcome == outcome and OperationState.model_validate_json(state.model_dump_json()) == state
    for receipt in ["a", "b"] + ["c"] * 300:                # a conflict, then replies it ignores
        reconcile(state, Evidence(transport="ok", status="SUCCEEDED", receipt_id=receipt))
    assert state.outcome == CONFLICT and OperationState.model_validate_json(state.model_dump_json()) == state
