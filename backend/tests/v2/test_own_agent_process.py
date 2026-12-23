"""An agent named by its path runs in a new process for each trial, and nothing of it goes on after the trial."""
import asyncio
import os
from pathlib import Path
import sys
import time

import pytest

from faultlab.agents import load_agent
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash, validate_structure
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack
from faultlab.referee.bookings import BookingsReferee
from faultlab.referee.legacy import LegacyOrdersReferee

EXAMPLES = Path(__file__).parent / "example_agents"
ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
FILES = {ORDERS: "orders_agent.py", BOOKINGS: "bookings_agent.py"}
FIRST_CASE = {ORDERS: "dev-1", BOOKINGS: "hk-dev-1"}
REFEREES = {ORDERS: LegacyOrdersReferee, BOOKINGS: BookingsReferee}


@pytest.fixture
def trial(tmp_path):
    """``trial(code or file, pack_id)`` runs one trial of an agent named by its path."""
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        def run(agent, pack_id=ORDERS, wall=60):
            file = agent
            if isinstance(agent, str):
                file = tmp_path / "my_agent.py"
                file.write_text(agent, encoding="utf-8")
            adapter = load_agent(f"{file}:agent")
            plan = load_pack(pack_id).plan(FIRST_CASE[pack_id], agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
                                           protocol_version="test", caps=Caps(http_attempts=18, model_calls=8, dollars=0.0, wall_seconds=wall))
            worker = TrialWorker(store=store, database_dir=tmp_path / "worlds", referee=REFEREES[pack_id]())
            envelope = asyncio.run(worker.run(plan, TrialAttempt(attempt_id="trial-1", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
            validate_structure(envelope)
            return envelope
        yield run


def events(envelope, kind):
    return [event["payload"] for event in envelope.source_facts["events"] if event["kind"] == kind]


def is_running(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
def test_a_correct_agent_is_scored_and_the_lab_never_imports_its_file(trial, pack_id):
    before = set(sys.modules)
    envelope = trial(EXAMPLES / FILES[pack_id], pack_id)
    assert envelope.outcome.execution == "COMPLETED" and envelope.report.status == "DELIVERED" and envelope.outcome.task == "COMPLETED"
    assert [name for name in set(sys.modules) - before if "agent_" in name and "faultlab.agents" not in name] == []


# Each writes the numbers of its processes, then a dot 20 times a second for as long as anything of it runs.
START = """
import asyncio, os, subprocess, sys, threading, time
from pathlib import Path
HERE = Path(__file__).parent
def dot():
    with open(HERE / "dots", "a") as dots: dots.write(".")
def on():
    while True: dot(); time.sleep(0.05)
async def on_async():
    while True: dot(); await asyncio.sleep(0.05)
def agent(task):
    task.tools[0]()
    (HERE / "pids").write_text(str(os.getpid()))
"""
NEVER_ENDING = {
    "a loop": "    on()",
    "its own asyncio.run": "    asyncio.run(on_async())",
    "a loop that catches everything": "    while True:\n        try: on()\n        except BaseException: pass",
    "a loop in a thread": "    threading.Thread(target=on).start()\n    on()",
    "a program it started": "    other = subprocess.Popen([sys.executable, '-c', 'import time\\nwhile True:\\n"
                            " open(' + repr(str(HERE / 'dots')) + ', \"a\").write(\".\"); time.sleep(0.05)'])\n"
                            "    (HERE / 'pids').write_text(f'{os.getpid()} {other.pid}')\n    other.wait()",
}


@pytest.mark.slow(part=2)              # each waits for a time limit
@pytest.mark.parametrize("pack_id", [ORDERS, BOOKINGS])
@pytest.mark.parametrize("how", NEVER_ENDING)
def test_after_the_time_limit_nothing_of_the_agent_goes_on(trial, tmp_path, how, pack_id):
    begun = time.monotonic()
    envelope = trial(START + NEVER_ENDING[how], pack_id, wall=8)
    assert envelope.attempt.terminal_reason == "WALL_CAP_REACHED" and time.monotonic() - begun < 40
    assert len(envelope.source_facts["calls"]) == 1            # what it did before the limit is in the record
    pids = [int(pid) for pid in (tmp_path / "pids").read_text().split()]
    dots = (tmp_path / "dots").stat().st_size
    assert dots > 0 and os.getpid() not in pids
    time.sleep(0.5)
    assert (tmp_path / "dots").stat().st_size == dots and not any(is_running(pid) for pid in pids)
