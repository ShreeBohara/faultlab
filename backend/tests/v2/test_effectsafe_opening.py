"""effectsafe: what a journal needs to be opened, and which files it opens."""
from pathlib import Path
import sqlite3
from threading import Barrier, Thread

import pytest

from effectsafe import UNKNOWN, Intent, Journal, JournalError, ToolContract
from effectsafe.journal import FORMAT

OLD_FILE = Path(__file__).with_name("effectsafe_journal_0689c4c.sql")
PAY = ToolContract(name="pay", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay")


def pay(operation_id="op-1"):
    return Intent(operation_id=operation_id, action="pay", scope="account-1", payload={"cents": 500})


def number(path, new=None):
    db = sqlite3.connect(path)
    try:
        if new is not None:
            db.execute(f"PRAGMA user_version={new}")
        return db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        db.close()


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


def test_an_empty_path_is_refused_because_nothing_would_be_kept():
    with pytest.raises(JournalError, match="path"):
        Journal("", namespace="run")


def test_a_new_file_carries_the_format_number_and_opening_it_again_writes_nothing(tmp_path):
    path = tmp_path / "journal.sqlite3"
    with Journal(path, namespace="run") as journal:
        journal.prepare(pay(), PAY)
    before = path.read_bytes()
    assert number(path) == FORMAT > 0
    with Journal(path, namespace="run") as journal:
        assert len(journal.operations()) == 1
    assert path.read_bytes() == before


def test_a_file_from_a_newer_version_is_refused_and_left_alone(tmp_path):
    path = tmp_path / "journal.sqlite3"
    number(path, FORMAT + 1)
    before = path.read_bytes()
    with pytest.raises(JournalError, match=f"newer version.*{FORMAT + 1}.*{FORMAT}"):
        Journal(path, namespace="run")
    assert path.read_bytes() == before
    path.unlink()                                          # and nothing keeps it open


@pytest.fixture
def old_file(tmp_path):
    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(OLD_FILE.read_text(encoding="utf-8"))
    db.close()
    assert number(path) == 0
    return path


def test_an_older_file_is_brought_to_the_current_format_when_it_is_opened_for_writing(old_file):
    with Journal(old_file, namespace="run") as journal:
        assert journal.operation("lost")["state"].outcome == UNKNOWN
    assert number(old_file) == FORMAT


def test_an_older_file_that_cannot_be_written_is_read_as_it_is(old_file):
    old_file.chmod(0o444)
    with Journal(old_file, namespace="run") as journal:
        assert len(journal.operations()) == 3
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            journal.dispatch_with_key("lost")
    old_file.chmod(0o644)
    assert number(old_file) == 0


def test_an_older_file_in_a_folder_that_cannot_be_written_is_read_as_it_is(old_file):
    old_file.parent.chmod(0o555)
    try:
        with Journal(old_file, namespace="run") as journal:
            assert len(journal.operations()) == 3
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                journal.dispatch_with_key("lost")
    finally:
        old_file.parent.chmod(0o755)
    assert number(old_file) == 0


def test_an_upgrade_that_is_interrupted_leaves_the_older_file_as_it_was(old_file, monkeypatch):
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **named: connect(*args, **{**named, "timeout": 0.05}))
    reader = connect(old_file, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM operations").fetchall()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        Journal(old_file, namespace="run")
    reader.execute("COMMIT")
    assert reader.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='key_uses'").fetchone()[0] == 0
    reader.close()
    with Journal(old_file, namespace="run") as journal:
        assert len(journal.operations()) == 3
    assert number(old_file) == FORMAT


def test_many_journals_may_create_the_same_file_at_once(tmp_path):
    path, start, errors = tmp_path / "journal.sqlite3", Barrier(6), []

    def create(n):
        try:
            start.wait(20)
            with Journal(path, namespace="run") as journal:
                journal.prepare(pay(f"op-{n}"), PAY)
        except Exception as error:
            errors.append(repr(error))
    threads = [Thread(target=create, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    with Journal(path, namespace="run") as journal:
        assert len(journal.operations()) == 6
