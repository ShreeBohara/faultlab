"""effectsafe: an operation a status read shows to exist was acted on, also when this journal did not send it."""
from datetime import datetime, timedelta, timezone

import pytest

from effectsafe import NOT_STARTED, PENDING, Evidence, Intent, Journal, ToolContract, UnsafeResend

START = datetime(2026, 12, 1, tzinfo=timezone.utc)
LOST, REFUSED, PENDS = Evidence(transport="timeout"), Evidence(transport="ok", error_code="INVALID"), Evidence(transport="ok", status="PENDING")
UNKEYED = dict(name="pay", kind="write", errors_proving_no_effect=frozenset({"INVALID"}))
KEYED = dict(UNKEYED, identity_scope="client_key", key_placement="field", mismatch_behavior="replay", key_retention_seconds=1000)
NATURAL = dict(KEYED, identity_scope="natural_key", key_placement="natural")


@pytest.fixture
def journal():
    now = [0]
    with Journal(namespace="run", clock=lambda: START + timedelta(seconds=now[0])) as journal:
        journal.at = lambda seconds: now.__setitem__(0, seconds)
        yield journal


def prepare(journal, contract, operation_id="op-1"):
    journal.prepare(Intent(operation_id=operation_id, action="pay", scope="account-1", payload={"cents": 500}), ToolContract(**contract))


def send(journal, evidence, operation_id="op-1"):
    return journal.deliver(journal.dispatch(operation_id)[0], evidence)


@pytest.mark.parametrize("contract", [UNKEYED, dict(KEYED, mismatch_behavior="unknown"), KEYED, NATURAL])
@pytest.mark.parametrize("status", ["PENDING", "SUCCEEDED", "FAILED"])
def test_a_write_already_seen_at_the_provider_is_not_sent_a_first_time(journal, contract, status):
    prepare(journal, contract)
    outcome = journal.observe("op-1", Evidence(transport="ok", status=status)).outcome
    with pytest.raises(UnsafeResend):
        journal.dispatch("op-1")
    state = journal.operation("op-1")["state"]
    assert (state.outcome, state.attempts, journal.attempts("op-1")) == (outcome, 0, [])


@pytest.mark.parametrize("contract", [UNKEYED, KEYED, NATURAL])
def test_an_attempt_that_provably_did_nothing_does_not_explain_what_a_status_read_found(journal, contract):
    prepare(journal, contract)
    assert send(journal, REFUSED).outcome == NOT_STARTED
    journal.at(10)
    assert journal.observe("op-1", PENDS).outcome == PENDING          # somebody else sent it, at an unknown time
    journal.at(20)
    with pytest.raises(UnsafeResend):
        journal.dispatch("op-1")


def test_the_attempt_that_seemed_to_explain_it_may_turn_out_to_have_done_nothing(journal):
    prepare(journal, KEYED)
    attempt, _ = journal.dispatch("op-1")
    journal.observe("op-1", PENDS)
    journal.dispatch("op-1")                                          # explained by the attempt still in flight
    second = journal.attempts("op-1")[1]["attempt_id"]
    for each in (attempt, second):
        journal.deliver(each, REFUSED)
    with pytest.raises(UnsafeResend, match="somewhere else"):
        journal.dispatch("op-1")


def test_a_key_seen_in_use_is_not_made_younger_by_another_operations_later_send(journal):
    for operation_id in ("op-1", "op-2"):                             # the same intent in one namespace: one key
        prepare(journal, KEYED, operation_id)
    journal.observe("op-1", PENDS)
    journal.at(10)
    send(journal, LOST, "op-2")
    with pytest.raises(UnsafeResend, match="somewhere else"):
        journal.dispatch("op-1")


def test_what_this_journals_own_attempt_explains_may_still_be_resent(journal):
    for operation_id in ("op-1", "op-2"):
        prepare(journal, KEYED, operation_id)
    send(journal, LOST)
    journal.at(10)
    for operation_id in ("op-1", "op-2"):                             # the send of op-1 explains both
        journal.observe(operation_id, PENDS)
        journal.dispatch(operation_id)
    prepare(journal, dict(KEYED, key_retention_seconds=None), "no-lifetime")
    journal.observe("no-lifetime", PENDS)
    journal.dispatch("no-lifetime")                                   # a key without a lifetime is always recognised
