"""effectsafe journal files: a file an earlier version wrote, or another process, opens, accepts its contract and continues."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from effectsafe import FAILED, PENDING, SUCCEEDED, UNKNOWN, Evidence, Intent, Journal, JournalError, ToolContract, UnsafeResend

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
        sent = journal.dispatch_with_key("lost")
        assert (sent.original_bytes, sent.key) == (operation["original_bytes"], operation["key"])
        assert journal.deliver(sent.attempt_id, Evidence(transport="ok", status="SUCCEEDED", receipt_id="r-9")).outcome == SUCCEEDED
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
        attempt = journal.dispatch_with_key("words").attempt_id
        assert journal.deliver(attempt, Evidence(transport="ok", status="PAID")).outcome == UNKNOWN
        assert journal.observe("words", Evidence(transport="ok", status="PAID")).unresolved == 2     # a status read adds no attempt


@pytest.mark.parametrize("seconds, allowed", [(3599, True), (3600, False)])
def test_a_key_an_earlier_version_sent_expires_counting_from_that_dispatch(old_file, seconds, allowed):
    contract = ToolContract(**{**CHARGE.model_dump(), "key_retention_seconds": 3600})
    with Journal(old_file, namespace="run") as journal:
        sent = datetime.fromisoformat(journal.attempts("expiring")[0]["dispatched_at"])
    with Journal(old_file, namespace="run", clock=lambda: sent + timedelta(seconds=seconds)) as journal:
        journal.prepare(charge("expiring"), contract)
        if allowed:
            journal.dispatch_with_key("expiring")
        else:
            with pytest.raises(UnsafeResend, match="may have forgotten"):
                journal.dispatch_with_key("expiring")


def test_a_file_that_cannot_be_written_can_still_be_read(old_file):
    old_file.chmod(0o444)
    with Journal(old_file, namespace="run") as journal:
        assert {o["operation_id"]: o["state"].attempts for o in journal.operations()} == {"lost": 1, "expiring": 1, "words": 1}
        assert len(journal.attempts("lost")) == len(journal.deliveries("lost")) == 1


def test_an_old_operation_whose_key_had_no_declared_place_opens_and_continues_but_never_in_silence(old_file):
    edit(old_file, "lost", "contract", lambda contract: contract.update(key_placement=None))
    with Journal(old_file, namespace="run") as journal:
        with pytest.raises(JournalError, match="does not say.*dispatch_with_key"):
            journal.dispatch("lost")
        sent = journal.dispatch_with_key("lost")
        assert sent.key == journal.operation("lost")["key"] and sent.key_placement is None
        assert journal.deliver(sent.attempt_id, Evidence(transport="ok", status="SUCCEEDED")).outcome == SUCCEEDED


def test_an_old_operation_with_a_word_that_was_both_pending_and_terminal_opens_and_stays_pending_on_it(old_file):
    edit(old_file, "lost", "contract", lambda contract: contract.update(pending_states=["PENDING", "SUCCEEDED"]))
    with Journal(old_file, namespace="run") as journal:
        assert len(journal.operations()) == 3
        assert journal.observe("lost", Evidence(transport="ok", status="SUCCEEDED")).outcome == PENDING
        assert journal.observe("lost", Evidence(transport="ok", status="FAILED")).outcome == FAILED


@pytest.fixture(params=["header", "field"])
def old_keyed(request, old_file):
    """The old file with the key of its operation "lost" in each place; also the contract, and the key that was sent."""
    if request.param == "field":
        with sqlite3.connect(old_file) as db:
            sent = db.execute("SELECT key FROM operations WHERE operation_id='lost'").fetchone()[0]
        db.close()
        edit(old_file, "lost", "contract", lambda contract: contract.update(key_placement="field"))
        edit(old_file, "lost", "original_bytes", lambda payload: payload.update(idempotency_key=sent))
    with Journal(old_file, namespace="run") as journal:
        key = journal.operation("lost")["key"]
    assert key.startswith("key-")
    return old_file, CHARGE.model_copy(update={"key_placement": request.param}), key


def test_an_old_operation_is_sent_again_with_its_old_key(old_keyed):
    # A new key for a request the provider may already have would be a second payment.
    path, contract, key = old_keyed
    with Journal(path, namespace="run") as journal:
        pinned = journal.operation("lost")["original_bytes"]
        assert journal.prepare(charge("lost"), contract)["key"] == key
        sent = journal.dispatch_with_key("lost")
        assert (sent.key, sent.original_bytes) == (key, pinned)
        assert (key in sent.original_bytes) == (contract.key_placement == "field")


def test_the_same_payload_keeps_the_old_key_of_its_file_under_a_new_operation_id_too(old_keyed):
    path, contract, key = old_keyed
    same = charge("lost").model_copy(update={"operation_id": "lost-again"})
    with Journal(path, namespace="run") as journal:
        assert journal.prepare(same, contract)["key"] == key
        assert journal.prepare(charge("new"), contract)["key"].startswith("effect-send-")      # a payload the file does not know
    with Journal(path, namespace="another-run") as journal:
        assert journal.prepare(same.model_copy(update={"operation_id": "other"}), contract)["key"].startswith("effect-send-")
        if contract.key_placement == "field":
            with pytest.raises(JournalError, match="cannot change"):
                journal.prepare(charge("lost"), contract)
