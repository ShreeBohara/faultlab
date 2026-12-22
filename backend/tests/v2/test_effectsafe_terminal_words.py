"""effectsafe and a provider's own words: a contract says which terminal words mean success; nothing is guessed."""
import json

import pytest
from pydantic import ValidationError

from effectsafe import CONFLICT, FAILED, PENDING, SUCCEEDED, UNKNOWN, Evidence, Intent, Journal, OperationState, ToolContract, reconcile
from faultlab.packs import load_pack
from faultlab.packs.base import contract_json

BASE = dict(name="charge", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay", status_lookup="get_charge")
WORDS = dict(terminal_states=frozenset({"PAID", "COMPLETED", "DECLINED"}), success_states=frozenset({"PAID", "COMPLETED"}),
             failure_states=frozenset({"DECLINED"}))


def intent(operation_id="op-1"):
    return Intent(operation_id=operation_id, action="charge", scope="account-1", payload={"cents": 500})


@pytest.mark.parametrize("word, outcome", [("PAID", SUCCEEDED), ("COMPLETED", SUCCEEDED), ("DECLINED", FAILED)])
def test_a_declared_word_is_recorded_with_its_declared_meaning(tmp_path, word, outcome):
    path = tmp_path / "journal.sqlite3"
    with Journal(path, namespace="run") as journal:
        journal.prepare(intent(), ToolContract(**BASE, **WORDS))
        attempt, _ = journal.dispatch("op-1")
        journal.deliver(attempt, Evidence(transport="timeout"))
        assert journal.observe("op-1", Evidence(transport="ok", status=word, receipt_id="r-1")).outcome == outcome
    with Journal(path, namespace="run") as journal:                        # the declaration is stored with the operation
        operation = journal.prepare(intent(), ToolContract(**BASE, **WORDS))
        assert operation["contract"] == ToolContract(**BASE, **WORDS) and operation["state"].outcome == outcome
        attempt, _ = journal.dispatch("op-1")
        other = "DECLINED" if outcome == SUCCEEDED else "PAID"
        assert journal.deliver(attempt, Evidence(transport="ok", status=other)).outcome == CONFLICT


def test_two_success_words_agree_with_each_other():
    with Journal(namespace="run") as journal:
        journal.prepare(intent(), ToolContract(**BASE, **WORDS))
        attempt, _ = journal.dispatch("op-1")
        journal.deliver(attempt, Evidence(transport="ok", status="COMPLETED", receipt_id="r-1"))
        assert journal.observe("op-1", Evidence(transport="ok", status="PAID", receipt_id="r-1")).outcome == SUCCEEDED


@pytest.mark.parametrize("words, complaint", [
    (dict(terminal_states=frozenset({"PAID", "FAILED"})), "PAID"),                                           # no meaning at all
    (dict(terminal_states=frozenset({"PAID", "DECLINED"}), success_states=frozenset({"PAID"})), "DECLINED"),  # the rest is not implied
    (dict(success_states=frozenset({"SUCCEEDED", "PAID"})), "PAID"),                                          # a meaning, but not terminal
    (dict(success_states=frozenset({"SUCCEEDED", "FAILED"})), "FAILED"),                                      # two meanings
    (dict(success_states=frozenset({"FAILED"}), failure_states=frozenset({"SUCCEEDED"})), "opposite.*FAILED, SUCCEEDED"),
    (dict(success_states=frozenset({"SUCCEEDED", "FAILED"}), failure_states=frozenset()), "opposite.*FAILED"),
    (dict(terminal_states=frozenset({"PAID"}), success_states=frozenset({"PAID"}), failure_states=frozenset({"SUCCEEDED"})), "opposite.*SUCCEEDED"),
])
def test_a_contract_whose_words_do_not_add_up_is_refused_when_it_is_created(words, complaint):
    with pytest.raises(ValidationError, match=complaint):
        ToolContract(**BASE, **words)


@pytest.mark.parametrize("words, complaint", [
    (dict(pending_states=frozenset({"PENDING", "SUCCEEDED"})), "SUCCEEDED"), (dict(pending_states=frozenset({"FAILED"})), "FAILED"),
    (dict(terminal_states=frozenset({"PENDING", "FAILED"}), success_states=frozenset({"PENDING"})), "PENDING")])
def test_a_word_that_is_both_pending_and_terminal_is_refused(words, complaint):
    with pytest.raises(ValidationError, match=f"both pending and terminal: {complaint}"):
        ToolContract(**BASE, **words)


def test_reconcile_never_settles_an_operation_on_a_word_that_is_also_pending():
    state = reconcile(OperationState(attempts=1), Evidence(transport="ok", status="SUCCEEDED"), pending_states=frozenset({"SUCCEEDED"}))
    assert state.outcome == PENDING


def test_the_standard_words_need_no_declaration():
    assert ToolContract(**BASE).terminal_states == {"SUCCEEDED", "FAILED"}
    assert ToolContract(**BASE, terminal_states=frozenset({"SUCCEEDED"})).terminal_states == {"SUCCEEDED"}
    assert ToolContract(**BASE, terminal_states=frozenset({"DONE", "FAILED"}), success_states=frozenset({"DONE"})).success_states == {"DONE"}


def test_reconcile_leaves_a_terminal_word_without_a_meaning_unsettled():
    state = reconcile(OperationState(attempts=1), Evidence(transport="ok", status="PAID"), terminal_states=frozenset({"PAID"}))
    assert state.outcome == UNKNOWN and state.unresolved == 1
    state = reconcile(OperationState(attempts=1), Evidence(transport="ok", status="PAID"), terminal_states=frozenset({"PAID"}),
                      success_states=frozenset({"PAID"}))
    assert state.outcome == SUCCEEDED


def test_declared_meanings_never_change_what_a_standard_contract_looks_like():
    # Both task fingerprints and every stored contract are made of this JSON.
    text = ToolContract(**BASE).model_dump_json()
    assert set(json.loads(text)) == {"name", "kind", "identity_scope", "key_placement", "key_retention_seconds", "mismatch_behavior",
                                     "commit_boundary", "status_lookup", "pending_states", "terminal_states",
                                     "errors_proving_no_effect", "retry_safe_errors"}
    assert load_pack("orders.upgrade_then_confirm/v1").digest() == "6956e1d5754ac96e8130b4f62aa733707391d690b118ce7b18738b3f6920f961"
    assert load_pack("bookings.move_with_hold/v1").digest() == "fd9d0a242479110bb54b4da93817182d568a17fcda941023ed6f8ac2ee8715ca"
    custom = ToolContract(**BASE, **WORDS)
    assert ToolContract.model_validate_json(custom.model_dump_json()) == custom == ToolContract(**custom.model_dump())
    # A pack with its own words gets a fingerprint that is the same in every process: the words are written in sorted order.
    assert contract_json(custom)["success_states"] == ["COMPLETED", "PAID"] and contract_json(custom)["failure_states"] == ["DECLINED"]
