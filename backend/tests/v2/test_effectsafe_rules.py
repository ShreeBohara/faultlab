"""effectsafe rules: a refused resend is a reason, not the end of the hook; and only an unknown operation has no state."""
import asyncio
import sqlite3

import pytest

from effectsafe import Evidence, Intent, Interpreter, Journal, Rule, RulePolicy, Step, ToolContract
from effectsafe.rules import holds

HOLD = ToolContract(name="hold", kind="write")
RETRY = Step(op="retry_original", operation="op-1")


class Executor:
    def __init__(self, journal, error=None):
        self.journal, self.error, self.log = journal, error, []

    async def resend(self, operation):
        self.log.append(f"resend:{operation}")
        if self.error:
            raise self.error
        self.journal.dispatch(operation)

    async def wait(self, ticks):
        self.log.append(f"wait:{ticks}")


@pytest.fixture
def journal():
    with Journal(namespace="run") as journal:
        journal.prepare(Intent(operation_id="op-1", action="hold", scope="room-1"), HOLD)
        journal.deliver(journal.dispatch("op-1")[0], Evidence(transport="timeout"))
        yield journal


def invoke(journal, executor, *rules, gate="write"):
    policy = RulePolicy(version="1", rules=tuple(Rule(hook="h", operation="op-1", steps=steps) for steps in rules))
    return asyncio.run(Interpreter(policy, journal, executor).invoke("h", "p-1", gate=gate))


def test_a_refused_resend_is_recorded_and_the_other_steps_and_rules_still_run(journal):
    executor = Executor(journal)
    result = invoke(journal, executor, (RETRY, Step(op="wait", ticks=2)), (Step(op="require_receipt", operation="op-1"),))
    assert executor.log == ["resend:op-1", "wait:2"] and len(journal.attempts("op-1")) == 1
    assert result.steps_run == ["retry_original:op-1", "wait", "require_receipt:op-1"]
    assert result.reasons == ["UNSAFE_RESEND_REFUSED:op-1", "RECEIPT_REQUIRED:op-1"]
    assert result.blocked and not result.final_requested                 # blocked for the missing receipt


def test_a_refused_resend_alone_blocks_nothing(journal):
    result = invoke(journal, Executor(journal), (RETRY,))
    assert result.reasons == ["UNSAFE_RESEND_REFUSED:op-1"] and not result.blocked and not result.final_requested


def test_any_other_error_of_a_resend_is_not_hidden(journal):
    with pytest.raises(ConnectionError):
        invoke(journal, Executor(journal, ConnectionError("down")), (RETRY,))


@pytest.mark.parametrize("condition", ["receipt_missing", "pending", "outcome_uncertain", "terminal_failure", "succeeded"])
def test_a_journal_that_cannot_be_read_answers_no_condition(journal, condition):
    assert holds(journal, "op-unknown", condition) == (condition == "receipt_missing")    # never prepared: nothing happened
    journal.close()
    with pytest.raises(sqlite3.ProgrammingError):
        holds(journal, "op-1", condition)


def test_a_damaged_operation_is_not_taken_for_one_that_was_never_prepared(journal):
    journal._db.execute("UPDATE operations SET state='{}x'")
    with pytest.raises(ValueError):
        holds(journal, "op-1", "outcome_uncertain")
    with pytest.raises(ValueError):
        invoke(journal, Executor(journal), (Step(op="require_receipt", operation="op-1"),))
