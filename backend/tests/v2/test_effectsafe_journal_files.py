"""effectsafe journal files: a file an earlier version wrote, or another process, opens, accepts its contract and continues."""
import json
from pathlib import Path
import sqlite3

import pytest

from effectsafe import FAILED, SUCCEEDED, UNKNOWN, Evidence, Intent, Journal, JournalError, ToolContract

OLD_FILE = Path(__file__).with_name("effectsafe_journal_0689c4c.sql")
CHARGE = ToolContract(name="charge", kind="write", identity_scope="client_key", key_placement="header", mismatch_behavior="replay")


def charge(operation_id):
    return Intent(operation_id=operation_id, action="charge", scope="account-1", payload={"cents": 500, "for": operation_id})


@pytest.fixture
def old_file(tmp_path):
    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as db:
        db.executescript(OLD_FILE.read_text(encoding="utf-8"))
    db.close()
    return path


def edit(path, operation_id, column, change):
    """Rewrite one JSON column of an operation, as another writer of the same file could have left it."""
    with sqlite3.connect(path) as db:
        value = json.loads(db.execute(f"SELECT {column} FROM operations WHERE operation_id=?", (operation_id,)).fetchone()[0])
        change(value)
        db.execute(f"UPDATE operations SET {column}=? WHERE operation_id=?", (json.dumps(value, separators=(",", ":")), operation_id))
    db.close()


@pytest.mark.parametrize("words", [["FAILED", "SUCCEEDED"], ["SUCCEEDED", "FAILED"]])
def test_a_reopened_journal_accepts_the_same_contract_whatever_order_its_sets_were_written_in(old_file, words):
    # The order in which a process writes a set of words changes from process to process; the promise does not.
    edit(old_file, "lost", "contract", lambda contract: contract.update(terminal_states=words))
    with Journal(old_file, namespace="run") as journal:
        operation = journal.prepare(charge("lost"), CHARGE)
        assert operation["state"].outcome == UNKNOWN and operation["contract"] == CHARGE
        attempt, sent = journal.dispatch("lost")
        assert sent == operation["original_bytes"]
        assert journal.deliver(attempt, Evidence(transport="ok", status="SUCCEEDED", receipt_id="r-9")).outcome == SUCCEEDED
        with pytest.raises(JournalError, match="contract cannot change"):
            journal.prepare(charge("lost"), CHARGE.model_copy(update={"mismatch_behavior": "conflict"}))


def test_an_old_operation_whose_words_were_never_declared_stays_readable_and_is_not_guessed_at_again(old_file):
    # 0689c4c took PAID for a failure. What it recorded is left as it was; from now on the word settles nothing.
    with Journal(old_file, namespace="run") as journal:
        assert len(journal.operations()) == 3
        operation = journal.operation("words")
        assert operation["state"].outcome == FAILED and operation["state"].last_status == "PAID"
        assert operation["contract"].undeclared_terminal_states == {"PAID"}
        assert journal.deliveries("words")[0]["evidence"]["status"] == "PAID"
        history = list(operation["state"].history)
        assert journal.observe("words", Evidence(transport="ok", status="PAID")).history == history + ["observed:ok:PAID"]
    edit(old_file, "words", "state", lambda state: state.update(outcome="UNKNOWN", unresolved=1, receipt_id=None, last_status=None))
    with Journal(old_file, namespace="run") as journal:
        attempt, _ = journal.dispatch("words")
        assert journal.deliver(attempt, Evidence(transport="ok", status="PAID")).outcome == UNKNOWN
        assert journal.observe("words", Evidence(transport="ok", status="PAID")).unresolved == 2     # a status read adds no attempt
