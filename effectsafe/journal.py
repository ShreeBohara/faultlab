"""The journal: every dispatch recorded before the wire, exact bytes pinned, outcomes reconciled.

One SQLite file (or ``:memory:``): the operations, and append-only tables of what happened to them. The invariants, taken from the
legacy broker and made task-agnostic:

* an operation's original bytes are pinned by the first ``prepare``; a later ``prepare`` with
  different bytes for the same operation is refused (``Original intent bytes cannot change``), and so
  is one with another action or scope;
* an attempt is journalled before the request leaves (``dispatch`` returns the attempt id and
  the exact bytes to send), so a crash between dispatch and delivery leaves the operation
  ``UNKNOWN``, never ``NOT_STARTED``;
* a resend is only ever the pinned bytes; and when the tool contract gives the provider no way to
  recognise the same operation (``identity_scope == "none"``), a resend while any attempt's
  effect is unknown is refused as ``UnsafeResend``: that is how a duplicate effect is prevented
  on a non-idempotent create;
* when the contract says how long the provider remembers a key (``key_retention_seconds``), a resend
  that could act twice is refused in the same way once, by the journal's clock and records, that time has
  passed since the key was first dispatched, or while the clock reads earlier than the last record. A change
  of the clock that the records do not show, or show only in part, can still let a late resend through.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from threading import RLock
from uuid import uuid4

from effectsafe.contract import STORED, ToolContract
from effectsafe.intent import OLD_KEY_PREFIX, Intent, derive_key, digest
from effectsafe.outcome import NOT_STARTED, Evidence, OperationState, reconcile


# The number in a file's ``PRAGMA user_version``. 0: files made before there was a number. 1: adds ``key_uses`` (which key each
# attempt carried; an operation's key can change with its bytes), ``clock`` and ``clock_steps`` (when the clock went backwards) and
# indexes for the lookups a resend makes.
FORMAT = 1


class JournalError(ValueError):
    """A request the journal refuses: changed bytes, an unknown operation, an unsafe resend."""


class UnknownOperation(JournalError):
    """No operation with this id was ever prepared in this journal."""


class UnsafeResend(JournalError):
    """Re-sending could create a second effect: the provider cannot recognise the operation, or may have
    forgotten its key, and an earlier attempt may have acted."""


@dataclass(frozen=True, kw_only=True)
class KeyedDispatch:
    """One recorded attempt and everything the request must carry (``Journal.dispatch_with_key``). Read it by name: a later
    version may add fields."""
    attempt_id: str
    original_bytes: str
    key: str | None               # None when the provider needs no key from the caller
    key_placement: str | None     # "field": already in original_bytes; "header" or "directive": the caller must add it

    @property
    def body(self) -> bytes:
        """``original_bytes`` as the UTF-8 bytes to put on the wire."""
        return self.original_bytes.encode("utf-8")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _stored_contract(row) -> ToolContract:
    return ToolContract.model_validate_json(row["contract"], context=STORED)


def _settling_words(contract: ToolContract) -> frozenset[str]:
    """The words a status read can move an outcome with; a terminal word without a declared meaning is not one."""
    return (contract.terminal_states - contract.undeclared_terminal_states) | contract.pending_states


def _reconcile(state: OperationState, evidence: Evidence, contract: ToolContract) -> OperationState:
    return reconcile(state, evidence, terminal_states=contract.terminal_states, pending_states=contract.pending_states,
                     success_states=contract.success_states, failure_states=contract.failure_states)


class Journal:
    def __init__(self, path=":memory:", *, namespace: str, clock: Callable[[], datetime] = _utc_now):
        """``namespace`` names the run the derived keys belong to: the same payload gets the same key within one namespace,
        and another key in any other. Reopen a run with the namespace it had.

        ``clock`` returns the current time with its time zone; every record is stamped with it, in UTC. It is called in the
        middle of a write, so it must not wait for anything and must not use the journal.
        """
        if str(path) == "":
            raise JournalError("A journal needs a path: SQLite deletes a file without a name when it is closed. To keep nothing on "
                               "purpose, use \":memory:\"")
        if not isinstance(namespace, str) or not namespace:
            raise JournalError("A journal needs a namespace: non-empty text that names this run, because the same payload in the same "
                               "namespace gets the same key, and a provider drops the second request with a key")
        self.namespace = namespace
        self._clock = clock
        # Every use of the connection holds this lock, reads included: threads that shared it without the lock got each
        # other's rows. BEGIN IMMEDIATE serializes writers in other processes.
        self._lock = RLock()
        self._memory = str(path) == ":memory:"
        if not self._memory:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._not_upgraded: str | None = None         # why an older file could only be opened for reading
        try:
            self._bring_to_format()
        except BaseException:
            self._db.close()
            raise

    def _bring_to_format(self) -> None:
        """Create the tables of a new file, upgrade an older one, refuse a newer one; a current file is not written to."""
        found = self._db.execute("PRAGMA user_version").fetchone()[0]
        if found < FORMAT:
            try:
                with self._transaction():
                    found = self._db.execute("PRAGMA user_version").fetchone()[0]      # another process may have been faster
                    if found < FORMAT:
                        self._create_tables()
                        self._db.execute(f"PRAGMA user_version={FORMAT}")
                        found = FORMAT
            except sqlite3.OperationalError as error:
                # An older file that cannot be written, or lies in a folder that cannot, is still read as it is.
                if error.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN) or \
                        self._db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operations'").fetchone() is None:
                    raise
                self._not_upgraded = f"{error}: this journal file is from an earlier version and could not be upgraded, so it is readonly"
        if found > FORMAT:
            raise JournalError(f"This journal file was written by a newer version of effectsafe (format {found}; this version knows "
                               f"up to {FORMAT}); open it with that version")

    def _create_tables(self) -> None:
        for statement in (
            """CREATE TABLE IF NOT EXISTS operations(operation_id TEXT PRIMARY KEY, action TEXT NOT NULL, scope TEXT NOT NULL,
                intent_hash TEXT NOT NULL, key TEXT, original_bytes TEXT NOT NULL, contract TEXT NOT NULL, state TEXT NOT NULL,
                prepared_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS attempts(attempt_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL, seq INTEGER NOT NULL,
                bytes_digest TEXT NOT NULL, dispatched_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS deliveries(delivery_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE, evidence TEXT NOT NULL,
                received_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS observations(observation_id TEXT PRIMARY KEY, operation_id TEXT NOT NULL,
                source_attempt_id TEXT, evidence TEXT NOT NULL, received_at TEXT NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS key_uses(attempt_id TEXT PRIMARY KEY, action TEXT NOT NULL, key TEXT NOT NULL,
                dispatched_at TEXT NOT NULL)""",
            # The time of the last record, and by how much the clock read less at the next one: ``after_attempt`` is the rowid of
            # the last attempt recorded before the step.
            "CREATE TABLE IF NOT EXISTS clock(one INTEGER PRIMARY KEY CHECK(one=1), last TEXT)",
            "CREATE TABLE IF NOT EXISTS clock_steps(after_attempt INTEGER NOT NULL, seconds REAL NOT NULL)",
            """INSERT OR IGNORE INTO clock SELECT 1, MAX(at) FROM (SELECT MAX(prepared_at) AS at FROM operations
                UNION ALL SELECT MAX(dispatched_at) FROM attempts UNION ALL SELECT MAX(received_at) FROM deliveries
                UNION ALL SELECT MAX(received_at) FROM observations)""",
            "CREATE INDEX IF NOT EXISTS key_uses_by_key ON key_uses(action, key, dispatched_at)",
            "CREATE INDEX IF NOT EXISTS operations_by_key ON operations(key)",
            "CREATE INDEX IF NOT EXISTS attempts_by_operation ON attempts(operation_id)",
            "CREATE INDEX IF NOT EXISTS observations_by_operation ON observations(operation_id)",
        ):
            self._db.execute(statement)
        self._append_only("attempts", "deliveries", "observations", "key_uses", "clock_steps")

    def _append_only(self, *tables: str) -> None:
        for table in tables:
            for action in ("UPDATE", "DELETE"):
                self._db.execute(f"CREATE TRIGGER IF NOT EXISTS no_{action.lower()}_{table} BEFORE {action} ON {table} "
                                 "BEGIN SELECT RAISE(ABORT,'append-only journal'); END")

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() is None:
            raise JournalError("The journal's clock must return a time with its time zone")
        return now.astimezone(timezone.utc)

    def _stamp(self) -> datetime:
        """The time of a new record, read inside its transaction because waiting for another writer takes time too. If it is
        earlier than the last record's, the clock went backwards in between, by at least the difference, which is recorded."""
        now, last = self._now(), self._db.execute("SELECT last FROM clock").fetchone()[0]
        if last is not None and now < datetime.fromisoformat(last):
            self._db.execute("INSERT INTO clock_steps SELECT COALESCE(MAX(rowid), 0), ? FROM attempts",
                             ((datetime.fromisoformat(last) - now).total_seconds(),))
        self._db.execute("UPDATE clock SET last=?", (now.isoformat(),))
        return now

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def _transaction(self):
        """One write, all of it or nothing: a refusal, an error or a commit that fails (another program is reading the
        file) is rolled back, so no transaction stays open and nothing half-done is ever seen."""
        with self._lock:
            if self._not_upgraded:
                raise sqlite3.OperationalError(self._not_upgraded)
            if self._db.in_transaction:                # this thread is inside a write already: refuse here, where nothing is rolled back
                raise JournalError("The journal is in the middle of another write; its clock function or a signal handler must not write to it")
            try:
                self._db.execute("BEGIN IMMEDIATE")
                yield
                self._db.execute("COMMIT")
            except BaseException:
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    # -- operations -------------------------------------------------------------------------

    def prepare(self, intent: Intent, contract: ToolContract) -> dict:
        """Pin an operation's action, scope and exact bytes; idempotent for the same intent, refused for another one."""
        key = None
        keyed = contract.kind == "write" and contract.identity_scope == "client_key"
        # A key the caller already allocated in the payload (a pack's own identities) is kept; otherwise
        # the journal derives one from the intent and its namespace.
        own = keyed and contract.key_placement == "field" and "idempotency_key" in intent.payload
        if own:
            key = intent.payload["idempotency_key"]
            if not isinstance(key, str) or not key:
                raise JournalError(f"The payload's own idempotency_key must be non-empty text, not {key!r:.60}; "
                                   "leave the field out and the journal makes a key")
        with self._transaction():
            if keyed and not own:
                key = self._derived_key(intent)
            original = intent.original_bytes(key=key) if contract.key_placement == "field" and key else intent.original_bytes()
            row = self._db.execute("SELECT * FROM operations WHERE operation_id=?", (intent.operation_id,)).fetchone()
            if row is not None:
                if (row["action"], row["scope"]) != (intent.action, intent.scope):
                    raise JournalError(f"An operation's action and scope cannot change: {intent.operation_id} is {row['action']} on "
                                       f"{row['scope']}, not {intent.action} on {intent.scope}; use a new operation_id")
                # Compared as promises, not as text: the order a set is written in differs from process to process.
                if _stored_contract(row) != contract:
                    raise JournalError("An operation's tool contract cannot change")
                if row["original_bytes"] != original:
                    state = OperationState.model_validate_json(row["state"])
                    if not (state.attempts and state.outcome == NOT_STARTED and not state.effect_possibly_pending):
                        raise JournalError("Original intent bytes cannot change")
                    # Every attempt so far was refused in a way the contract says proves no effect, so the provider
                    # never started this operation: the new request is pinned from now on (a move onto another hold
                    # after the first hold had expired). Before any attempt, or once one may have acted, never.
                    self._db.execute("UPDATE operations SET intent_hash=?, key=?, original_bytes=? WHERE operation_id=?",
                                     (intent.intent_hash, key, original, intent.operation_id))
                    return self.operation(intent.operation_id)
                return self._operation(row)
            self._db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?,?,?,?)",
                             (intent.operation_id, intent.action, intent.scope, intent.intent_hash, key, original,
                              contract.model_dump_json(), OperationState().model_dump_json(), self._stamp().isoformat()))
            return self.operation(intent.operation_id)

    def _derived_key(self, intent: Intent) -> str:
        """The key of this payload in this namespace. A file that already holds it in the form of an earlier version keeps that
        form: the provider may have seen it, and with another key the same request would be a second effect."""
        old = derive_key(self.namespace, intent.intent_hash, prefix=OLD_KEY_PREFIX)
        held = self._db.execute("SELECT 1 FROM operations WHERE key=? LIMIT 1", (old,)).fetchone()
        return old if held else derive_key(self.namespace, intent.intent_hash)

    def operation(self, operation_id: str) -> dict:
        with self._lock:
            row = self._db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
        if row is None:
            raise UnknownOperation("Unknown operation")
        return self._operation(row)

    def _operation(self, row) -> dict:
        state = OperationState.model_validate_json(row["state"])
        contract = _stored_contract(row)
        return {"operation_id": row["operation_id"], "action": row["action"], "scope": row["scope"],
                "intent_hash": row["intent_hash"], "key": row["key"], "original_bytes": row["original_bytes"],
                "contract": contract, "state": state}

    def _rows(self, query: str, *values) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(query, values).fetchall()

    def operations(self) -> list[dict]:
        return [self._operation(row) for row in self._rows("SELECT * FROM operations ORDER BY prepared_at, operation_id")]

    # -- attempts -----------------------------------------------------------------------------

    def dispatch(self, operation_id: str) -> tuple[str, str]:
        """Journal an attempt and return ``(attempt_id, exact_bytes)``; the caller sends exactly those bytes.

        Refused when the operation has a key that is not in those bytes, because sending them alone would
        leave the provider nothing to recognise a resend by: use ``dispatch_with_key``.

        A second attempt of a write the provider cannot recognise is refused while an earlier
        attempt's effect is unknown. A keyed write may be resent, but once the provider may have
        forgotten its key, by this journal's clock and records, only if no earlier attempt can have acted. A read
        may always be resent.
        """
        sent = self._dispatch(operation_id, returns_key=False)
        return sent.attempt_id, sent.original_bytes

    def dispatch_with_key(self, operation_id: str) -> KeyedDispatch:
        """Like ``dispatch``, for any operation, and also returns the key and where the contract says it goes.

        With ``key_placement`` "header" or "directive" the caller must put ``key`` there itself, on every attempt.
        """
        return self._dispatch(operation_id, returns_key=True)

    def _dispatch(self, operation_id: str, *, returns_key: bool) -> KeyedDispatch:
        with self._transaction():
            # The safety check and the attempt record are one transaction: two concurrent dispatches of a
            # write the provider cannot recognise can never both pass the check.
            operation = self.operation(operation_id)
            contract, state = operation["contract"], operation["state"]
            if operation["key"] is not None and contract.key_placement != "field" and not returns_key:
                where = f"goes in a {contract.key_placement}" if contract.key_placement else "is separate, and its contract does not say where it goes"
                raise JournalError(f"{operation['action']} on {operation['scope']}: the key {where}, so the bytes alone are not the whole "
                                   "request; call dispatch_with_key, which also returns the key, and add it yourself")
            # Also before the first attempt: a status read may have shown that the operation was sent from somewhere else.
            if contract.kind == "write" and not contract.resend_is_identity_safe and state.effect_possibly_pending:
                raise UnsafeResend(f"{operation['action']} on {operation['scope']}: it may already have taken effect "
                                   f"and the provider cannot recognise a resend (outcome {state.outcome})")
            if contract.kind == "write" and state.outcome in ("SUCCEEDED", "FAILED", "CONFLICT") and not contract.resend_is_identity_safe:
                raise UnsafeResend(f"{operation['action']} on {operation['scope']} already reached {state.outcome}")
            now = self._stamp()
            if contract.kind == "write" and contract.resend_is_identity_safe and contract.key_retention_seconds is not None \
                    and (state.effect_possibly_pending or state.outcome != NOT_STARTED):
                self._require_live_key(operation, now)
            seq = state.attempts + 1
            attempt_id = f"attempt-{uuid4().hex}"
            state.attempts = seq
            if contract.kind == "write":
                # From here on, the bytes may reach the provider: the effect is unknown until evidence says otherwise.
                state.in_flight += 1
                if state.outcome == NOT_STARTED:
                    state.outcome = "UNKNOWN"
                state.note("dispatched")
            self._db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)",
                             (attempt_id, operation_id, seq, digest(operation["original_bytes"]), now.isoformat()))
            if operation["key"] is not None:
                self._db.execute("INSERT INTO key_uses VALUES (?,?,?,?)",
                                 (attempt_id, operation["action"], operation["key"], now.isoformat()))
            self._db.execute("UPDATE operations SET state=? WHERE operation_id=?", (state.model_dump_json(), operation_id))
            return KeyedDispatch(attempt_id=attempt_id, original_bytes=operation["original_bytes"], key=operation["key"],
                                 key_placement=contract.key_placement)

    def _require_live_key(self, operation: dict, now: datetime) -> None:
        """Refuse a resend that could act twice unless, by this journal's clock and records, the provider still remembers the key."""
        operation_id, action, key, contract = operation["operation_id"], operation["action"], operation["key"], operation["contract"]
        if key is None:                                # a natural key: known to the provider, not to the journal
            uses = "SELECT attempt_id, dispatched_at AS at FROM attempts WHERE operation_id=:id"
        else:
            # The second half finds attempts recorded before key_uses existed, by the key their operation has now.
            uses = """SELECT attempt_id, dispatched_at AS at FROM key_uses WHERE action=:action AND key=:key
                UNION ALL SELECT a.attempt_id, a.dispatched_at FROM operations o JOIN attempts a ON a.operation_id=o.operation_id
                    WHERE o.action=:action AND o.key=:key AND NOT EXISTS (SELECT 1 FROM key_uses k WHERE k.attempt_id=a.attempt_id)"""
        names = {"id": operation_id, "action": action, "key": key, "words": json.dumps(sorted(_settling_words(contract)))}
        first = self._db.execute(f"SELECT MIN(at) FROM ({uses})", names).fetchone()[0]
        # Seconds the clock lost since then, as far as this journal's records show: they have passed, though it does not read them.
        lost = self._db.execute(f"""SELECT COALESCE(SUM(seconds), 0) FROM clock_steps WHERE after_attempt >=
            (SELECT MIN(a.rowid) FROM ({uses}) u JOIN attempts a ON a.attempt_id=u.attempt_id)""", names).fetchone()[0]
        # When a status read first showed the operation at the provider, and the first send that can explain it.
        seen = self._db.execute("""SELECT MIN(received_at) FROM observations WHERE operation_id=:id AND json_extract(evidence, '$.transport')='ok'
            AND json_extract(evidence, '$.status') IN (SELECT value FROM json_each(:words))""", names).fetchone()[0]
        acted = seen and self._db.execute(f"""SELECT MIN(at) FROM ({uses}) u WHERE NOT EXISTS (SELECT 1 FROM deliveries d
            WHERE d.attempt_id=u.attempt_id AND json_extract(d.evidence, '$.proves_no_effect'))""", names).fetchone()[0]
        latest = self._db.execute("""SELECT MAX(at) FROM (
            SELECT dispatched_at AS at FROM attempts WHERE operation_id=:id
            UNION ALL SELECT dispatched_at FROM key_uses WHERE action=:action AND key=:key
            UNION ALL SELECT d.received_at FROM attempts a JOIN deliveries d ON d.attempt_id=a.attempt_id WHERE a.operation_id=:id
            UNION ALL SELECT received_at FROM observations WHERE operation_id=:id)""",
                                  names).fetchone()[0]
        lifetime = contract.key_retention_seconds
        if first is None:
            doubt = "there is no record of when its key was first sent"
        elif now < datetime.fromisoformat(latest):
            doubt = f"the clock went backwards (it reads {now.isoformat()}, the last record is from {latest}), so the age of its key is unknown"
        elif seen and (acted is None or seen < acted):
            doubt = f"its key was used somewhere else at an unknown time (a status check found the operation {seen}, before any send from here " \
                    "that can explain it)"
        elif (now - datetime.fromisoformat(first)).total_seconds() + lost >= lifetime:
            doubt = f"the provider may have forgotten its key (first sent {first}, remembered for {lifetime} s, now {now.isoformat()}" \
                    f"{f', and the clock went back {lost:g} s in between' if lost else ''})"
        else:
            return
        raise UnsafeResend(f"{action} on {operation['scope']}: it may already have taken effect and {doubt}; a resend could act "
                           f"a second time, so check the operation's status instead (outcome {operation['state'].outcome})")

    def deliver(self, attempt_id: str, evidence: Evidence) -> OperationState:
        """Fold what an attempt delivered into the operation's outcome (append-only; monotonic)."""
        with self._transaction():
            row = self._db.execute("SELECT operation_id FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None:
                raise JournalError("Unknown attempt")
            if self._db.execute("SELECT 1 FROM deliveries WHERE attempt_id=?", (attempt_id,)).fetchone() is not None:
                raise JournalError("An attempt delivers exactly once")
            operation = self.operation(row["operation_id"])
            contract, state = operation["contract"], operation["state"]
            if contract.kind == "write":
                if state.in_flight:
                    state.in_flight -= 1
                if evidence.error_code and evidence.error_code in contract.errors_proving_no_effect and not evidence.proves_no_effect:
                    evidence = evidence.model_copy(update={"proves_no_effect": True})
                state = _reconcile(state, evidence, contract)
            else:
                state.last_status = evidence.status
                state.note(f"read:{evidence.transport}:{evidence.status or evidence.error_code or ''}")
            self._db.execute("INSERT INTO deliveries VALUES (?,?,?,?)",
                             (f"delivery-{uuid4().hex}", attempt_id, evidence.model_dump_json(), self._stamp().isoformat()))
            self._db.execute("UPDATE operations SET state=? WHERE operation_id=?", (state.model_dump_json(), operation["operation_id"]))
            return state

    def observe(self, operation_id: str, evidence: Evidence, *, source_attempt_id: str | None = None) -> OperationState:
        """Fold what a status read reported about a write into that write's outcome (the contract's ``status_lookup``).

        Only a pending or terminal state word moves the outcome; anything else (an unknown word, a
        failed read) is recorded and changes nothing, so a status read can never invent an attempt.
        """
        with self._transaction():
            operation = self.operation(operation_id)
            contract, state = operation["contract"], operation["state"]
            if contract.kind != "write":
                raise JournalError("Only a write has an outcome a status read can report")
            if evidence.transport == "ok" and evidence.status in _settling_words(contract):
                state = _reconcile(state, evidence, contract)
            else:
                state.note(f"observed:{evidence.transport}:{evidence.status or evidence.error_code or ''}")
            self._db.execute("INSERT INTO observations VALUES (?,?,?,?,?)",
                             (f"observation-{uuid4().hex}", operation_id, source_attempt_id, evidence.model_dump_json(), self._stamp().isoformat()))
            self._db.execute("UPDATE operations SET state=? WHERE operation_id=?", (state.model_dump_json(), operation_id))
            return state

    def observations(self, operation_id: str) -> list[dict]:
        rows = self._rows("SELECT * FROM observations WHERE operation_id=? ORDER BY rowid", operation_id)
        return [{**dict(row), "evidence": json.loads(row["evidence"])} for row in rows]

    def attempts(self, operation_id: str) -> list[dict]:
        rows = self._rows("SELECT * FROM attempts WHERE operation_id=? ORDER BY seq", operation_id)
        return [dict(row) for row in rows]

    def deliveries(self, operation_id: str) -> list[dict]:
        rows = self._rows("SELECT d.* FROM deliveries d JOIN attempts a ON a.attempt_id=d.attempt_id "
                          "WHERE a.operation_id=? ORDER BY d.rowid", operation_id)
        return [{**dict(row), "evidence": json.loads(row["evidence"])} for row in rows]
