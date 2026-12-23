"""effectsafe: threads that share one journal never see each other's rows, half-written states or a crash."""
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread

import pytest

from effectsafe import UNKNOWN, Intent, Journal, ToolContract

ROOT = Path(__file__).resolve().parents[3]
HOLD = ToolContract(name="hold", kind="write")
READS = {"operation": lambda journal: journal.operation("op-1")["state"].attempts, "operations": lambda journal: journal.operations()[0]["state"].attempts,
         "attempts": lambda journal: len(journal.attempts("op-1")), "deliveries": lambda journal: journal.deliveries("op-1"),
         "observations": lambda journal: journal.observations("op-1")}


@pytest.mark.parametrize("name", READS)
def test_a_read_waits_for_another_threads_transaction(name):
    # The clock is read inside dispatch's transaction, so a clock that waits holds the transaction open.
    inside, go_on, read, seen = Event(), Event(), Event(), []

    def clock():
        if blocking:
            inside.set()
            go_on.wait(20)
        return datetime(2026, 12, 1, tzinfo=timezone.utc)

    blocking = False
    with Journal(namespace="run", clock=clock) as journal:
        journal.prepare(Intent(operation_id="op-1", action="hold", scope="room-1"), HOLD)
        blocking = True
        writer = Thread(target=lambda: journal.dispatch("op-1"))
        reader = Thread(target=lambda: (seen.append(READS[name](journal)), read.set()))
        writer.start()
        assert inside.wait(20)
        reader.start()
        early = read.wait(0.2)
        go_on.set()
        writer.join(20)
        reader.join(20)
        assert not early and seen == [{"deliveries": [], "observations": []}.get(name, 1)]
        assert journal.operation("op-1")["state"].outcome == UNKNOWN


STRESS = """
import json, threading, time
from effectsafe import Evidence, Intent, Journal, ToolContract
contract = ToolContract(name="hold", kind="write", identity_scope="client_key", key_placement="field", mismatch_behavior="replay")
journal, wrong, end = Journal(namespace="run"), [], time.monotonic() + 1.5
for n in range(4):
    journal.prepare(Intent(operation_id=f"o{n}", action="hold", scope="a", payload={"n": n}), contract)
def loop(step, n):
    try:
        while time.monotonic() < end and not wrong:
            step(n)
    except BaseException as error:
        wrong.append(repr(error))
def read(n):
    if journal.operation(f"o{n}")["operation_id"] != f"o{n}" or len(journal.operations()) != 4:
        wrong.append("read another operation")
def write(n):
    attempt, sent = journal.dispatch(f"o{n}")
    if json.loads(sent)["n"] != n:
        wrong.append("dispatched another operation's bytes")
    journal.deliver(attempt, Evidence(transport="timeout"))
    if len(journal.attempts(f"o{n}")) != len(journal.deliveries(f"o{n}")):
        wrong.append("attempts and deliveries differ")
threads = [threading.Thread(target=loop, args=job) for job in ((read, 0), (read, 1), (read, 2), (write, 0), (write, 3))]
[thread.start() for thread in threads]; [thread.join() for thread in threads]
print(wrong)
"""


def test_threads_reading_and_writing_one_journal_neither_mix_rows_nor_crash():
    # In a process of its own: before the reads took the lock, this ended in a segmentation fault or never ended.
    done = subprocess.run([sys.executable, "-c", STRESS], capture_output=True, text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert (done.returncode, done.stdout.strip()) == (0, "[]"), done.stderr[-500:]
