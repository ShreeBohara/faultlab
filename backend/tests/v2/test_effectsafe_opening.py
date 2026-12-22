"""effectsafe: what a journal needs to be opened, and which files it opens."""
import pytest

from effectsafe import Intent, Journal, JournalError, ToolContract

PAY = ToolContract(name="pay", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay")


def pay(operation_id="op-1"):
    return Intent(operation_id=operation_id, action="pay", scope="account-1", payload={"cents": 500})


def test_a_journal_does_not_open_without_a_namespace(tmp_path):
    # Two journals with one namespace give the same payload the same key, so the second of two real payments is dropped.
    with pytest.raises(TypeError, match="namespace"):
        Journal()
    for empty in ("", None):
        with pytest.raises(JournalError, match="namespace"):
            Journal(tmp_path / "journal.sqlite3", namespace=empty)
    assert list(tmp_path.iterdir()) == []
    with Journal(namespace="monday") as one, Journal(namespace="tuesday") as other:
        assert one.prepare(pay(), PAY)["key"] != other.prepare(pay(), PAY)["key"]
