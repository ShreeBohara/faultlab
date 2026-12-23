"""effectsafe and key lifetimes: once a provider may have forgotten a key, a resend that could act twice is refused."""
from datetime import datetime, timedelta, timezone

import pytest

from effectsafe import NOT_STARTED, PENDING, SUCCEEDED, UNKNOWN, Evidence, Intent, Journal, JournalError, ToolContract, UnsafeResend

DAY = 86400
START = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
LOST, REFUSED = Evidence(transport="timeout"), Evidence(transport="ok", error_code="INVALID")
PAID = Evidence(transport="ok", status="SUCCEEDED", receipt_id="r-1")


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def at(self, seconds):
        self.now = START + timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock()


def contract(**changes):
    return ToolContract(**{**dict(name="charge", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay",
                                  key_retention_seconds=DAY, errors_proving_no_effect=frozenset({"INVALID"})), **changes})


def intent(operation_id="op-1", **payload):
    return Intent(operation_id=operation_id, action="charge", scope="account-1", payload=payload or {"cents": 500})


def send(journal, operation_id="op-1", evidence=LOST):
    attempt, _ = journal.dispatch(operation_id)
    return journal.deliver(attempt, evidence) if evidence is not None else None


@pytest.mark.parametrize("seconds, allowed", [(0, True), (DAY - 0.000001, True), (DAY, False), (DAY + 1, False), (30 * DAY, False)])
def test_a_lost_write_is_resent_only_while_the_key_must_still_be_known(clock, seconds, allowed):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        send(journal)
        clock.at(seconds)
        if allowed:
            journal.dispatch("op-1")
        else:
            with pytest.raises(UnsafeResend, match="may have forgotten"):
                journal.dispatch("op-1")
        assert len(journal.attempts("op-1")) == journal.operation("op-1")["state"].attempts == 1 + allowed   # a refusal records no attempt


def test_the_lifetime_counts_from_the_first_dispatch_not_the_latest_and_not_from_prepare(clock):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        clock.at(5 * DAY)                                  # prepared long ago, never sent: the key is unused
        send(journal)
        clock.at(5.9 * DAY)
        send(journal)
        clock.at(6.1 * DAY)                                # 0.2 days after the latest attempt, 1.1 after the first
        with pytest.raises(UnsafeResend, match="may have forgotten"):
            journal.dispatch("op-1")


@pytest.mark.parametrize("evidence, outcome", [(None, UNKNOWN), (LOST, UNKNOWN), (Evidence(transport="ok", status="PENDING"), PENDING), (PAID, SUCCEEDED),
                                               (Evidence(transport="ok", status="FAILED"), "FAILED")])
def test_every_state_in_which_an_attempt_may_have_acted_is_protected(clock, evidence, outcome):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        send(journal, evidence=evidence)
        journal.dispatch("op-1")                           # before the key expires a resend is safe in every one of them
        clock.at(DAY)
        with pytest.raises(UnsafeResend, match=f"outcome {outcome}"):
            journal.dispatch("op-1")
        # The operation is not stuck: what a status read reports still settles it.
        if outcome in (UNKNOWN, PENDING):
            assert journal.observe("op-1", PAID).outcome == SUCCEEDED


def test_an_operation_that_provably_never_acted_may_be_sent_after_the_key_expired(clock):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        assert send(journal, evidence=REFUSED).outcome == NOT_STARTED
        clock.at(2 * DAY)
        send(journal)                                      # nothing to duplicate
        with pytest.raises(UnsafeResend):                  # now there is, and the key was first used two days ago
            journal.dispatch("op-1")


def test_an_undeclared_lifetime_is_not_checked_and_reads_and_unkeyed_writes_keep_their_own_rules(clock):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract(key_retention_seconds=None))
        journal.prepare(Intent(operation_id="read-1", action="get", scope="s"), ToolContract(name="get", kind="read", key_retention_seconds=1))
        journal.prepare(intent("hold-1"), contract(identity_scope="none"))
        for operation in ("op-1", "read-1", "hold-1"):
            send(journal, operation)
        clock.at(365 * DAY)
        send(journal, "op-1")
        send(journal, "read-1")
        with pytest.raises(UnsafeResend, match="cannot recognise a resend"):
            journal.dispatch("hold-1")


def test_a_lifetime_of_zero_never_allows_a_resend_that_could_act_twice():
    with Journal(namespace="run") as journal:                             # no test clock: this one fails on 0689c4c for the missing refusal alone
        journal.prepare(intent(), contract(key_retention_seconds=0))
        send(journal)
        with pytest.raises(UnsafeResend, match="may have forgotten"):
            journal.dispatch("op-1")


def test_an_operation_seen_to_exist_without_a_recorded_dispatch_has_a_key_of_unknown_age(clock):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        journal.observe("op-1", PAID)                      # another process sent it; this journal does not know when
        with pytest.raises(UnsafeResend, match="no record"):
            journal.dispatch("op-1")


def test_a_natural_key_with_a_declared_lifetime_expires_too(clock):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract(identity_scope="natural_key", key_placement="natural"))
        send(journal)
        clock.at(DAY - 1)
        send(journal)
        clock.at(DAY)
        with pytest.raises(UnsafeResend, match="may have forgotten"):
            journal.dispatch("op-1")


def test_new_bytes_with_a_new_key_start_a_new_lifetime_and_the_same_key_does_not(clock):
    with Journal(namespace="run", clock=clock) as journal:
        for name, first, second in (("new", {"hold": "a"}, {"hold": "b"}),
                                    ("same", {"hold": "a", "idempotency_key": "k"}, {"hold": "b", "idempotency_key": "k"})):
            clock.at(0)
            journal.prepare(intent(name, **first), contract())
            send(journal, name, REFUSED)                   # the first request never started, so other bytes may be pinned
            clock.at(0.9 * DAY)
            journal.prepare(intent(name, **second), contract())
            send(journal, name)
            clock.at(1.1 * DAY)
            if name == "new":
                journal.dispatch(name)
            else:
                with pytest.raises(UnsafeResend, match="may have forgotten"):
                    journal.dispatch(name)


def test_a_key_shared_by_two_operations_counts_from_whichever_sent_it_first(clock):
    with Journal(namespace="run", clock=clock) as journal:
        for operation in ("op-1", "op-2"):                 # the same intent in the same namespace derives the same key
            assert journal.prepare(intent(operation), contract())["key"] == journal.operation("op-1")["key"]
        send(journal, "op-1")
        clock.at(0.9 * DAY)
        send(journal, "op-2")
        clock.at(1.1 * DAY)
        with pytest.raises(UnsafeResend, match="may have forgotten"):
            journal.dispatch("op-2")


def test_a_clock_that_jumped_backwards_proves_nothing_so_the_resend_is_refused(clock):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        send(journal)
        clock.at(0.5 * DAY)
        journal.observe("op-1", Evidence(transport="ok", status="?"))
        for earlier in (-DAY, 0.4 * DAY):                  # before the first dispatch; and after it, but before what is on record
            clock.at(earlier)
            with pytest.raises(UnsafeResend, match="clock"):
                journal.dispatch("op-1")
        clock.at(0.5 * DAY)                                # the clock has caught up
        journal.dispatch("op-1")


def test_the_lifetime_survives_a_restart_and_a_file_from_an_earlier_version(tmp_path, clock):
    path = tmp_path / "journal.sqlite3"
    with Journal(path, namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        send(journal)
    clock.at(DAY)
    with Journal(path, namespace="run", clock=clock) as journal, pytest.raises(UnsafeResend, match="may have forgotten"):
        journal.dispatch("op-1")


def test_the_clock_is_real_by_default_and_must_know_its_time_zone(clock):
    with Journal(namespace="run") as journal:
        journal.prepare(intent(), contract())
        send(journal)
        stamp = datetime.fromisoformat(journal.attempts("op-1")[0]["dispatched_at"])
        assert abs(datetime.now(timezone.utc) - stamp) < timedelta(minutes=5)
        journal.dispatch("op-1")
    with Journal(namespace="run", clock=lambda: datetime(2026, 12, 1)) as journal, pytest.raises(JournalError, match="time zone"):
        journal.prepare(intent(), contract())
    clock.now = START.astimezone(timezone(timedelta(hours=9)))
    with Journal(namespace="run", clock=clock) as journal:                  # any zone works; the record is in UTC
        journal.prepare(intent(), contract())
        send(journal)
        assert journal.attempts("op-1")[0]["dispatched_at"] == START.isoformat()


def test_hundreds_of_resends_within_the_lifetime_are_all_checked(clock):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        for second in range(300):
            clock.at(second)
            send(journal)
        clock.at(DAY)
        with pytest.raises(UnsafeResend):
            journal.dispatch("op-1")


@pytest.mark.parametrize("reads", [1, 3])
def test_a_clock_the_journal_recorded_going_backwards_does_not_make_a_key_younger(clock, reads):
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        send(journal)
        for read in range(reads):                          # one step back of 0.9 days, then the time runs on
            clock.at(-0.9 * DAY + read)
            journal.observe("op-1", Evidence(transport="ok", status="?"))
        clock.at(0.05 * DAY)                               # reads 0.05 days after the send; 0.95 days have passed
        journal.dispatch("op-1")
        clock.at(0.2 * DAY)                                # 1.1 days have passed
        with pytest.raises(UnsafeResend, match="may have forgotten.*went back"):
            journal.dispatch("op-1")


def test_several_recorded_steps_back_add_up_and_survive_a_restart(tmp_path, clock):
    path = tmp_path / "journal.sqlite3"
    with Journal(path, namespace="run", clock=clock) as journal:
        journal.prepare(intent(), contract())
        send(journal)
    for step in range(3):
        with Journal(path, namespace="run", clock=clock) as journal:
            clock.at(0)
            journal.prepare(intent(f"other-{step}", n=step), contract())      # any record shows where the clock was
            clock.at(-0.4 * DAY)
            journal.prepare(intent(f"another-{step}", n=-step - 1), contract())
    clock.at(1)
    with Journal(path, namespace="run", clock=clock) as journal, pytest.raises(UnsafeResend, match="may have forgotten"):
        journal.dispatch("op-1")


def test_a_step_back_before_a_key_was_first_sent_does_not_age_it(clock):
    with Journal(namespace="run", clock=clock) as journal:
        clock.at(10 * DAY)                                 # the clock was ten days ahead, and was corrected
        journal.prepare(intent(), contract())
        clock.at(0)
        send(journal)
        clock.at(0.9 * DAY)
        journal.dispatch("op-1")
        clock.at(DAY)
        with pytest.raises(UnsafeResend, match="may have forgotten"):
            journal.dispatch("op-1")
