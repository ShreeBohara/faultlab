"""effectsafe and where a key goes: a caller cannot send a keyed write without noticing that it must add the key itself."""
from dataclasses import FrozenInstanceError, replace
import json

import pytest
from pydantic import ValidationError

from effectsafe import NOT_STARTED, SUCCEEDED, UNKNOWN, Evidence, Intent, Journal, JournalError, ToolContract, UnsafeResend

LOST = Evidence(transport="timeout")


def contract(placement, **changes):
    return ToolContract(**{**dict(name="charge", kind="write", identity_scope="client_key", key_placement=placement, mismatch_behavior="replay"), **changes})


def intent(**payload):
    return Intent(operation_id="op-1", action="charge", scope="account-1", payload=payload or {"cents": 500})


@pytest.mark.parametrize("placement", [None, "natural"])
def test_a_client_key_contract_that_does_not_say_where_the_key_goes_is_refused(placement):
    with pytest.raises(ValidationError, match="key_placement"):
        contract(placement)


def test_contracts_without_a_client_key_need_no_placement():
    for scope in ("none", "natural_key", "server_task"):
        contract(None, identity_scope=scope)
    ToolContract(name="get", kind="read")


@pytest.mark.parametrize("placement", ["header", "directive"])
def test_plain_dispatch_refuses_a_key_that_is_not_in_the_bytes_and_names_the_method_that_returns_it(placement):
    with Journal(namespace="run") as journal:
        key = journal.prepare(intent(), contract(placement))["key"]
        with pytest.raises(JournalError, match=f"{placement}.*dispatch_with_key"):
            journal.dispatch("op-1")
        state = journal.operation("op-1")["state"]       # nothing was sent, so nothing is recorded
        assert state.outcome == NOT_STARTED and state.attempts == 0 and journal.attempts("op-1") == []
        sent = journal.dispatch_with_key("op-1")
        assert (sent.key, sent.key_placement) == (key, placement) and key not in sent.original_bytes
        assert json.loads(sent.original_bytes) == {"cents": 500}
        assert journal.deliver(sent.attempt_id, LOST).outcome == UNKNOWN
        again = journal.dispatch_with_key("op-1")        # the same key and the same bytes, as a new attempt
        assert replace(again, attempt_id=sent.attempt_id) == sent and again.attempt_id != sent.attempt_id
        assert journal.deliver(again.attempt_id, Evidence(transport="ok", status="SUCCEEDED", receipt_id="r")).outcome == SUCCEEDED


def test_plain_dispatch_still_returns_two_values_when_the_bytes_are_all_there_is_to_send():
    for keyed in (contract("field"), contract("natural", identity_scope="natural_key"), contract(None, identity_scope="none"),
                  ToolContract(name="get", kind="read")):
        with Journal(namespace="run") as journal:
            operation = journal.prepare(intent(), keyed)
            attempt_id, sent = journal.dispatch("op-1")
            assert sent == operation["original_bytes"] and journal.attempts("op-1")[0]["attempt_id"] == attempt_id
            assert operation["key"] is None or operation["key"] in sent


def test_dispatch_with_key_works_for_every_operation_and_keeps_every_other_refusal():
    with Journal(namespace="run") as journal:
        operation = journal.prepare(intent(), contract("field"))
        sent = journal.dispatch_with_key("op-1")
        assert (sent.original_bytes, sent.key, sent.key_placement) == (operation["original_bytes"], operation["key"], "field")
    with Journal(namespace="run") as journal:
        journal.prepare(intent(), contract(None, identity_scope="none"))
        assert journal.dispatch_with_key("op-1").key is None
        with pytest.raises(UnsafeResend):
            journal.dispatch_with_key("op-1")
    with Journal(namespace="run") as journal:
        journal.prepare(intent(), contract("header", key_retention_seconds=0))
        journal.dispatch_with_key("op-1")
        with pytest.raises(UnsafeResend, match="may have forgotten"):
            journal.dispatch_with_key("op-1")


@pytest.mark.parametrize("own", [12345, "", None, True, ["k"], {"k": 1}])
def test_a_callers_own_key_that_is_not_text_is_refused_not_replaced(own):
    with Journal(namespace="run") as journal:
        with pytest.raises(JournalError, match="idempotency_key.*text"):
            journal.prepare(intent(cents=500, idempotency_key=own), contract("field"))
        assert journal.operations() == []
        # Only where the field is the key: in any other contract it is ordinary content, sent as it is.
        for operation_id, other in (("a", contract("header")), ("b", contract(None, identity_scope="none"))):
            body = intent(cents=500, idempotency_key=own).model_copy(update={"operation_id": operation_id})
            assert json.loads(journal.prepare(body, other)["original_bytes"]) == {"cents": 500, "idempotency_key": own}


def test_a_callers_own_text_key_is_kept_as_it_is():
    with Journal(namespace="run") as journal:
        operation = journal.prepare(intent(cents=500, idempotency_key="order-7"), contract("field"))
        assert operation["key"] == "order-7" and json.loads(operation["original_bytes"]) == {"cents": 500, "idempotency_key": "order-7"}


def test_a_keyed_dispatch_gives_the_exact_body_as_bytes_and_is_read_by_name():
    with Journal(namespace="run") as journal:
        journal.prepare(intent(name="Zoë ☃"), contract("header"))
        sent = journal.dispatch_with_key("op-1")
        assert sent.body == sent.original_bytes.encode("utf-8") == '{"name":"Zoë ☃"}'.encode("utf-8")
        with pytest.raises(TypeError):                   # not a tuple, so a field can be added without breaking a caller
            attempt, sent_bytes, key, placement = sent
        with pytest.raises(FrozenInstanceError):
            sent.key = "other"
