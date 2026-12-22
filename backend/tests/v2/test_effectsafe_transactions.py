"""effectsafe: a write that cannot be committed is undone and leaves the file free for everyone."""
import sqlite3

import pytest

from effectsafe import NOT_STARTED, Evidence, Intent, Journal, JournalError, ToolContract

HOLD = ToolContract(name="hold", kind="write", errors_proving_no_effect=frozenset({"INVALID"}))


def intent(operation_id, **payload):
    return Intent(operation_id=operation_id, action="hold", scope="room-1", payload=payload)


@pytest.mark.parametrize("prepare", ["a new operation", "new bytes"])
def test_a_prepare_that_another_programs_read_interrupts_is_undone_and_can_be_repeated(tmp_path, prepare):
    path = tmp_path / "journal.sqlite3"
    with Journal(path, namespace="run") as journal, Journal(path, namespace="run") as other:
        for each in (journal, other):
            each._db.execute("PRAGMA busy_timeout=50")                       # do not wait the default five seconds
        journal.prepare(intent("op-1", n=1), HOLD)
        attempt, _ = journal.dispatch("op-1")
        journal.deliver(attempt, Evidence(transport="ok", error_code="INVALID"))
        wanted = intent("op-2") if prepare == "a new operation" else intent("op-1", n=2)
        reader = sqlite3.connect(path, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM operations").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            journal.prepare(wanted, HOLD)
        reader.execute("COMMIT")
        reader.close()
        assert [operation["original_bytes"] for operation in journal.operations()] == ['{"n":1}']      # nothing half-done is visible
        other.prepare(intent("op-3"), HOLD)                                  # and nobody is locked out
        assert journal.prepare(wanted, HOLD)["original_bytes"] == wanted.original_bytes()
        assert journal.dispatch(wanted.operation_id)[1] == wanted.original_bytes()


def test_a_refused_prepare_leaves_no_transaction_open(tmp_path):
    path = tmp_path / "journal.sqlite3"
    with Journal(path, namespace="run") as journal, Journal(path, namespace="run") as other:
        journal.prepare(intent("op-1", n=1), HOLD)
        with pytest.raises(JournalError, match="cannot change"):
            journal.prepare(intent("op-1", n=2), HOLD)
        assert other.prepare(intent("op-2"), HOLD)["state"].outcome == NOT_STARTED
