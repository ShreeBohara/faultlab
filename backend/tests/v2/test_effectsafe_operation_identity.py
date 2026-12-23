"""effectsafe: an operation is one action on one resource; preparing it again as something else is refused."""
import pytest

from effectsafe import NOT_STARTED, UNKNOWN, Evidence, Intent, Journal, JournalError, ToolContract

PAY = ToolContract(name="pay", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay",
                   errors_proving_no_effect=frozenset({"INVALID"}))
HOLD = ToolContract(name="hold", kind="write", errors_proving_no_effect=frozenset({"INVALID"}))
OTHERS = [dict(action="refund"), dict(scope="account-2"), dict(action="refund", scope="account-2")]


def intent(payload=None, action="pay", scope="account-1"):
    return Intent(operation_id="op-1", action=action, scope=scope, payload=payload or {"cents": 500, "idempotency_key": "k-1"})


@pytest.mark.parametrize("contract", [PAY, HOLD])
@pytest.mark.parametrize("other", OTHERS)
def test_the_same_payload_for_another_action_or_resource_is_refused(contract, other):
    with Journal(namespace="run") as journal:
        first = journal.prepare(intent(), contract)
        with pytest.raises(JournalError, match="action and scope cannot change"):
            journal.prepare(intent(**other), contract)
        assert journal.prepare(intent(), contract) == first           # the original is untouched and still accepted
        journal.dispatch("op-1")
        with pytest.raises(JournalError, match="action and scope cannot change"):
            journal.prepare(intent(**other), contract)
        assert journal.operation("op-1")["state"].outcome == UNKNOWN


@pytest.mark.parametrize("other", OTHERS)
def test_new_bytes_after_a_refusal_that_proves_no_effect_are_still_for_the_same_action_and_resource(other):
    with Journal(namespace="run") as journal:
        journal.prepare(intent(), PAY)
        attempt, _ = journal.dispatch("op-1")
        assert journal.deliver(attempt, Evidence(transport="ok", error_code="INVALID")).outcome == NOT_STARTED
        changed = {"cents": 400, "idempotency_key": "k-1"}
        with pytest.raises(JournalError, match="action and scope cannot change"):
            journal.prepare(intent(changed, **other), PAY)
        operation = journal.prepare(intent(changed), PAY)
        assert '"cents":400' in operation["original_bytes"] and operation["intent_hash"] == intent(changed).intent_hash
