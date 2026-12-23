"""An agent named by its path runs in a new process for each trial, and nothing of it goes on after the trial."""
import asyncio
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from faultlab.agents import AgentLoadError, load_agent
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
        def run(agent, pack_id=ORDERS, wall=60, case=None):
            file = agent
            if isinstance(agent, str):
                file = tmp_path / "my_agent.py"
                file.write_text(agent, encoding="utf-8")
            adapter = load_agent(f"{file}:agent")
            plan = load_pack(pack_id).plan(case or FIRST_CASE[pack_id], agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
                                           protocol_version="test", caps=Caps(http_attempts=18, model_calls=8, dollars=0.0, wall_seconds=wall))
            worker = TrialWorker(store=store, database_dir=tmp_path / "worlds", referee=REFEREES[pack_id]())
            envelope = asyncio.run(worker.run(plan, TrialAttempt(attempt_id="trial-1", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
            validate_structure(envelope)
            return envelope
        yield run


def events(envelope, kind):
    return [event["payload"] for event in envelope.source_facts["events"] if event["kind"] == kind]


def is_running(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return state != "" and not state.startswith("Z")


def until(condition, seconds):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.05)
    return bool(condition())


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


# -- a call the agent gives up on -----------------------------------------------------------------------------------------------

GIVES_UP = """
import asyncio
async def agent(task):
    given_up, tools = False, {tool.name: tool for tool in task.tools}
    await tools["get_order"].call_async()
    try:
        await asyncio.wait_for(tools["update_order"].call_async(), 0.000001)
    except TimeoutError:
        given_up = True
    replies = [await tools["get_order"].call_async() for _ in range(2)]
    raise RuntimeError(f"given up: {given_up}, answered after that: {len(replies)}")
"""


def test_calls_after_one_the_agent_gave_up_on_are_answered(trial):
    """The answer to the upgrade is lost in this case. The lab simulates the delay, so only a very short wait ends before it."""
    envelope = trial(GIVES_UP, case="dev-2")
    assert events(envelope, "agent_failed")[0]["message"] == "given up: True, answered after that: 2"
    assert len(envelope.source_facts["calls"]) == 4


# -- loading ----------------------------------------------------------------------------------------------------------------------

def test_a_limit_that_comes_while_the_file_still_loads_is_no_result_of_the_agent(trial, tmp_path):
    slow = """
import time
from pathlib import Path
LOADED = Path(__file__).with_name("loaded")
if LOADED.exists(): time.sleep(20)
LOADED.touch()
def agent(task): return {}
"""
    envelope = trial(slow, wall=1)
    assert envelope.outcome.execution == "INFRA_ERROR" and envelope.attempt.terminal_reason == "ADAPTER_ERROR:AgentNotReady"
    assert envelope.outcome.task is None and envelope.source_facts["calls"] == [] == events(envelope, "agent_failed")


def test_a_file_that_never_finishes_loading_is_refused_with_one_sentence(tmp_path, monkeypatch):
    monkeypatch.setattr("faultlab.agents.process.LOAD_SECONDS", 3.0)
    (tmp_path / "my_agent.py").write_text("import time\ntime.sleep(600)\ndef agent(task): return {}\n")
    with pytest.raises(AgentLoadError, match=r"^my_agent.py could not be loaded: it was not loaded within 3 seconds$"):
        load_agent(f"{tmp_path / 'my_agent.py'}:agent")


def test_what_python_ignores_on_its_import_path_is_ignored(trial, tmp_path, monkeypatch):
    (tmp_path / "helps").mkdir()
    (tmp_path / "helps" / "faultlab_test_helper.py").write_text("ANSWER = 42\n")
    monkeypatch.setattr(sys, "path", [tmp_path / "nothing", str(tmp_path / "helps"), *sys.path])
    monkeypatch.setattr(sys, "argv", ["my program", tmp_path])
    envelope = trial("import sys, faultlab_test_helper\n"
                     "def agent(task): raise RuntimeError(f'{faultlab_test_helper.ANSWER} {sys.argv}')\n")
    assert events(envelope, "agent_failed")[0]["message"] == "42 ['my program']"


# -- the lab itself is ended ------------------------------------------------------------------------------------------------------

LAB = """
import asyncio, os, signal, sys
from pathlib import Path
signal.signal(signal.SIGINT, signal.default_int_handler)
from faultlab.agents import load_agent
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack
here = Path(sys.argv[1])
adapter = load_agent(f"{here / 'my_agent.py'}:agent")
plan = load_pack("orders.upgrade_then_confirm/v1").plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
    protocol_version="test", caps=Caps(http_attempts=18, model_calls=8, dollars=0.0, wall_seconds=100))
with TrialStore(here / "trials.sqlite3") as store:
    asyncio.run(TrialWorker(store=store, database_dir=here / "worlds").run(
        plan, TrialAttempt(attempt_id="trial-1", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
"""
AT_WORK = """
import os, subprocess, sys, time
from pathlib import Path
HERE = Path(__file__).parent
def stay():
    other = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(100)"])
    (HERE / "new").write_text(f"{os.getpid()} {other.pid}")
    (HERE / "new").rename(HERE / "pids")
    time.sleep(100)
"""
WHEN = {
    "the first load": "stay()\ndef agent(task): return {}\n",
    "the load for a trial": "if (HERE / 'loaded').exists(): stay()\n(HERE / 'loaded').touch()\ndef agent(task): return {}\n",
    "the trial": "def agent(task): stay()\n",
}


@pytest.mark.slow(part=2)              # each starts a lab and ends it
@pytest.mark.parametrize("how", [signal.SIGKILL, signal.SIGINT], ids=["killed", "ctrl-c"])
@pytest.mark.parametrize("when", WHEN)
def test_when_the_lab_is_ended_nothing_of_the_agent_is_left(tmp_path, when, how):
    """Not even a program that the agent has started and that ignores the request to stop."""
    (tmp_path / "my_agent.py").write_text(AT_WORK + WHEN[when])
    (tmp_path / "lab.py").write_text(LAB)
    lab = subprocess.Popen([sys.executable, str(tmp_path / "lab.py"), str(tmp_path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[3])})
    try:
        assert until((tmp_path / "pids").exists, 60)
        pids = [int(pid) for pid in (tmp_path / "pids").read_text().split()]
        lab.send_signal(how)
        lab.wait(10)
        assert until(lambda: not any(is_running(pid) for pid in pids), 5)
    finally:
        lab.kill()
        lab.wait()
