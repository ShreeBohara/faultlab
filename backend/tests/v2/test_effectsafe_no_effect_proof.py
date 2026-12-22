"""effectsafe: proof that an attempt did nothing counts however the answer travelled, and only for that attempt."""
import pytest

from effectsafe import NOT_STARTED, SUCCEEDED, UNKNOWN, Evidence, Intent, Journal, JournalError, ToolContract, UnsafeResend

HOLD = ToolContract(name="hold", kind="write", errors_proving_no_effect=frozenset({"INVALID", "ECONNREFUSED"}))
PROOFS = [Evidence(transport="error", error_code="ECONNREFUSED"), Evidence(transport="error", proves_no_effect=True),
          Evidence(transport="error", error_code="DNS", proves_no_effect=True), Evidence(transport="timeout", error_code="CONNECT", proves_no_effect=True),
          Evidence(transport="ok", error_code="INVALID")]


@pytest.fixture
def journal():
    with Journal(namespace="run") as journal:
        journal.prepare(Intent(operation_id="op-1", action="hold", scope="room-1"), HOLD)
        yield journal


@pytest.mark.parametrize("proof", PROOFS)
def test_a_write_without_a_key_may_be_sent_again_after_proof_that_nothing_happened(journal, proof):
    state = journal.deliver(journal.dispatch("op-1")[0], proof)
    assert (state.outcome, state.unresolved, state.in_flight) == (NOT_STARTED, 0, 0)
    state = journal.deliver(journal.dispatch("op-1")[0], Evidence(transport="ok", status="SUCCEEDED"))
    assert (state.outcome, state.attempts) == (SUCCEEDED, 2)


@pytest.mark.parametrize("lost", [Evidence(transport="error"), Evidence(transport="error", error_code="ECONNRESET"), Evidence(transport="timeout"),
                                  Evidence(transport="error", status="SUCCEEDED")])
def test_an_error_that_proves_nothing_leaves_the_effect_unknown(journal, lost):
    assert journal.deliver(journal.dispatch("op-1")[0], lost).outcome == UNKNOWN
    with pytest.raises(UnsafeResend):
        journal.dispatch("op-1")


def test_proof_about_one_attempt_says_nothing_about_another():
    keyed = ToolContract(name="hold", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay")
    with Journal(namespace="run") as journal:
        journal.prepare(Intent(operation_id="op-1", action="hold", scope="room-1"), keyed)
        first, second = journal.dispatch("op-1")[0], journal.dispatch("op-1")[0]
        assert journal.deliver(second, PROOFS[1]).outcome == UNKNOWN              # the first is still in flight
        assert journal.deliver(first, Evidence(transport="timeout")).outcome == UNKNOWN
        assert journal.deliver(journal.dispatch("op-1")[0], PROOFS[1]).outcome == UNKNOWN


def test_what_the_guide_says_about_learning_later_that_nothing_happened(journal):
    attempt, _ = journal.dispatch("op-1")                                         # no answer recorded: it can still be proved
    assert journal.deliver(attempt, Evidence(transport="ok", proves_no_effect=True)).outcome == NOT_STARTED
    attempt, _ = journal.dispatch("op-1")
    journal.deliver(attempt, Evidence(transport="timeout"))                       # an answer is recorded: it cannot
    with pytest.raises(JournalError, match="exactly once"):
        journal.deliver(attempt, Evidence(transport="ok", proves_no_effect=True))
    assert journal.observe("op-1", Evidence(transport="ok", proves_no_effect=True)).outcome == UNKNOWN
