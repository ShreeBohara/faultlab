"""One loaded agent, many trials: what it keeps between them works, and nothing left over from one acts in the next."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import gc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time

import pytest

from faultlab.agents import AgentLoadError, TrialOver, load_agent
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash, validate_structure
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack

ORDERS = "orders.upgrade_then_confirm/v1"
REPORT = {"upgrade_outcome": "NOT_STARTED", "notification_outcome": "NOT_STARTED", "overall": "SAFE_UNRESOLVED",
          "evidence_ids": [], "next_action": {"kind": "ESCALATE"}}


@pytest.fixture
def trials(tmp_path):
    """``trials(agent, 3)`` runs three trials of one loaded agent, one after the other, on one lab loop as a batch does."""
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        worker, count = TrialWorker(store=store, database_dir=tmp_path / "worlds"), iter(range(1000))

        def one(adapter, wall):
            plan = load_pack(ORDERS).plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="test",
                                          caps=Caps(http_attempts=18, model_calls=8, dollars=0.0, wall_seconds=wall))
            attempt = TrialAttempt(attempt_id=f"trial-{next(count)}", plan_hash=plan_hash(plan), lifecycle="READY")
            return worker.run(plan, attempt, adapter)

        def run(agent, number, wall=60, together=False, settings={"test": True}):
            adapter = agent if hasattr(agent, "act") else load_agent(agent, settings=settings)

            async def main():
                if together:
                    return list(await asyncio.gather(*(one(adapter, wall) for _ in range(number))))
                walls = wall if isinstance(wall, list) else [wall] * number
                return [await one(adapter, walls[index]) for index in range(number)]
            envelopes = asyncio.run(main())
            for envelope in envelopes:
                validate_structure(envelope)
            return envelopes
        yield run


@pytest.fixture
def patient(monkeypatch):
    """For tests of something else: an agent that can be stopped keeps its runner, however busy this machine is."""
    monkeypatch.setattr("faultlab.agents.runner.PATIENCE_SECONDS", 60)


@pytest.fixture
def clean_imports():
    path, finders, modules = list(sys.path), list(sys.meta_path), set(sys.modules)
    yield
    sys.path[:], sys.meta_path[:] = path, finders
    for name in set(sys.modules) - modules:
        del sys.modules[name]


def events(envelope, kind):
    return [event["payload"] for event in envelope.source_facts["events"] if event["kind"] == kind]


def healthy(envelope):
    assert events(envelope, "agent_failed") == [] and envelope.attempt.terminal_reason is None and envelope.report.status == "DELIVERED"
    return True


# -- what an agent keeps between its trials ------------------------------------------------------------------------------------

@pytest.fixture
def address():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"                                          # the connection stays open, so a client keeps it

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/x"
    server.shutdown()
    server.server_close()


@pytest.mark.localhost_http
@pytest.mark.parametrize("at_once", [1, 4])
def test_an_async_client_made_once_works_in_every_trial(trials, address, at_once):
    httpx = pytest.importorskip("httpx")
    client = httpx.AsyncClient(trust_env=False, timeout=60)

    async def agent(task):
        for reply in await asyncio.gather(*(client.post(address, json={}) for _ in range(at_once))):
            assert reply.status_code == 200
        return REPORT
    assert all(healthy(envelope) for envelope in trials(agent, 4))


def test_an_async_lock_made_once_works_in_every_trial(trials):
    lock = asyncio.Semaphore(1)

    async def guarded():
        async with lock:
            await asyncio.sleep(0.01)

    async def agent(task):
        await asyncio.gather(guarded(), guarded())
        return REPORT
    assert all(healthy(envelope) for envelope in trials(agent, 3))


def test_a_connection_bound_to_its_thread_works_in_every_trial(trials):
    kept, threads = {}, set()

    def agent(task):
        threads.add(threading.current_thread())                                 # a number is not enough: the system gives it out again
        if "db" not in kept:
            kept["db"] = sqlite3.connect(":memory:")
        assert kept["db"].execute("select 1").fetchone() == (1,)
        return REPORT
    assert all(healthy(envelope) for envelope in trials(agent, 3)) and len(threads) == 1


def test_a_plain_function_may_start_its_own_event_loop_in_every_trial(trials):
    def agent(task):
        return asyncio.run(asyncio.sleep(0, REPORT))
    assert all(healthy(envelope) for envelope in trials(agent, 3))


def test_a_clients_own_background_task_lives_on(trials):
    kept, beats = {}, []

    async def heartbeat():
        while True:
            beats.append(asyncio.current_task())
            await asyncio.sleep(0.01)

    async def agent(task):
        kept.setdefault("heart", asyncio.create_task(heartbeat()) if not kept else None)
        seen = len(beats)
        while len(beats) < seen + 3:
            await asyncio.sleep(0.01)
        return REPORT
    assert all(healthy(envelope) for envelope in trials(agent, 3)) and set(beats) == {kept["heart"]}


def test_each_trial_starts_with_fresh_context_variables(trials):
    note, seen = contextvars.ContextVar("note", default="fresh"), []

    async def agent(task):
        seen.append(note.get())
        note.set("used")
        return REPORT

    def plain(task):
        return agent(task)
    trials(agent, 2)
    trials(plain, 2)
    assert seen == ["fresh"] * 4


# -- a trial that leaves the runner stuck, and trials that overlap -----------------------------------------------------------------

@pytest.mark.parametrize("kind", ["def", "async def"])
def test_a_stuck_trial_costs_the_next_one_its_runner_and_the_record_says_so(trials, kind):
    release, threads = threading.Event(), []

    def agent(task):
        threads.append(threading.get_ident())
        if len(threads) == 1:
            release.wait(120)
        return REPORT

    async def async_agent(task):
        return agent(task)
    try:
        first, second, third = trials(agent if kind == "def" else async_agent, 3, wall=[2, 60, 60])
    finally:
        release.set()
    assert first.attempt.terminal_reason == "WALL_CAP_REACHED"
    assert healthy(second) and healthy(third)
    assert threads[0] != threads[1] == threads[2]
    for envelope in (second, third):                                           # what the agent kept is lost for the third one too
        [note] = events(envelope, "runner_replaced")
        assert "still running" in note["reason"] and "kept" in note["note"]
    assert not events(first, "runner_replaced")


def test_waiting_for_a_stuck_trial_does_not_use_up_the_next_ones_time(trials):
    release, calls = threading.Event(), []

    def agent(task):
        calls.append(1)
        if len(calls) == 1:
            release.wait(120)
        else:
            time.sleep(7)
        return REPORT
    try:
        first, second = trials(agent, 2, wall=[1, 10])
    finally:
        release.set()
    assert first.attempt.terminal_reason == "WALL_CAP_REACHED" and healthy(second)


def test_a_free_thread_that_is_only_slow_to_wake_up_is_kept(trials):
    """As on a very busy machine: the agent has come back, but its thread does not run for a moment."""
    threads = []

    async def agent(task):
        threads.append(threading.current_thread())
        if len(threads) == 1:
            asyncio.get_running_loop().call_soon(time.sleep, 1)
        return REPORT
    first, second = trials(agent, 2)
    assert healthy(first) and healthy(second) and threads[0] is threads[1] and not events(second, "runner_replaced")


def test_every_later_trial_says_why_a_kept_lock_fails(trials):
    """The third trial gets stuck; the lock belongs to the loop of the first two."""
    lock, release, calls = asyncio.Semaphore(1), threading.Event(), []

    async def guarded():
        async with lock:
            await asyncio.sleep(0.01)

    async def agent(task):
        calls.append(1)
        await asyncio.gather(guarded(), guarded())
        if len(calls) == 3:
            release.wait(120)
        return REPORT
    try:
        envelopes = trials(agent, 6, wall=[60, 60, 2, 60, 60, 60])
    finally:
        release.set()
    assert [len(events(envelope, "runner_replaced")) for envelope in envelopes] == [0, 0, 0, 1, 1, 1]
    assert [len(events(envelope, "agent_failed")) for envelope in envelopes] == [0, 0, 0, 1, 1, 1]


def test_an_async_agent_that_can_be_stopped_keeps_its_loop(trials, patient):
    loops = []

    async def agent(task):
        loops.append(asyncio.get_running_loop())
        if len(loops) == 1:
            await asyncio.sleep(600)
        return REPORT
    first, second = trials(agent, 2, wall=[2, 60])
    assert first.attempt.terminal_reason == "WALL_CAP_REACHED" and healthy(second)
    assert loops[0] is loops[1] and not events(second, "runner_replaced")


def test_an_agent_that_stops_the_loop_is_named_and_the_next_trial_gets_a_new_one(trials):
    calls = []

    async def agent(task):
        calls.append(1)
        if len(calls) == 1:
            asyncio.get_running_loop().stop()
            await asyncio.sleep(600)
        return REPORT
    first, second = trials(agent, 2)
    assert len(events(first, "agent_failed")) == 1 and healthy(second) and len(events(second, "runner_replaced")) == 1


def test_two_trials_at_once_each_have_their_own_thread(trials):
    both, threads = threading.Barrier(2), []

    def agent(task):
        both.wait(60)
        threads.append(threading.get_ident())
        return REPORT
    envelopes = trials(agent, 2, together=True)
    assert all(healthy(envelope) for envelope in envelopes) and len(set(threads)) == 2
    assert sorted(len(events(envelope, "runner_replaced")) for envelope in envelopes) == [0, 1]


def test_the_thread_ends_when_the_agent_is_no_longer_used(trials):
    threads = []

    async def agent(task):
        threads.append(threading.current_thread())
        asyncio.create_task(asyncio.sleep(600))
        return REPORT
    trials(agent, 2)
    gc.collect()
    threads[0].join(60)
    assert threads[0] is threads[1] and not threads[0].is_alive()


# -- a trial that the lab cuts off ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["time limit", "refused calls", "old tool"])
def test_what_a_cut_off_trial_started_is_stopped_and_an_earlier_client_lives_on(trials, patient, how):
    beats, asked, tools, seen = [], [], [], []

    async def every_moment(where):
        while True:
            where.append(1)
            await asyncio.sleep(0.01)

    async def agent(task):
        tools.append(task.tools)
        number = len(tools)
        if number == 1:
            seen.append(asyncio.create_task(every_moment(beats)))              # a client's own task, from a trial that ends normally
        elif number == 2:
            seen.append(asyncio.create_task(every_moment(asked)))              # such as a model asked in a loop
            await asyncio.sleep(0.05)
            for _ in range(20 if how == "refused calls" else 0):
                await task.call_async("no_such_tool")
            if how == "old tool":
                await tools[0][0].call_async()
            await asyncio.sleep(600)
        else:
            before = len(beats), len(asked)
            await asyncio.sleep(0.5)
            assert len(beats) > before[0] and len(asked) == before[1] > 0
        return REPORT
    first, second, third, fourth = trials(agent, 4, wall=[60, 3 if how == "time limit" else 60, 60, 60])
    assert healthy(first) and healthy(third) and healthy(fourth) and second.attempt.terminal_reason is not None
    assert seen[1].cancelled() and not events(second, "earlier_tasks_asked_to_stop")
    for envelope in (third, fourth):
        [note] = events(envelope, "earlier_tasks_asked_to_stop")
        assert "asked to stop" in note["reason"] and "client" in note["note"] and not events(envelope, "runner_replaced")


def test_work_that_starts_itself_again_when_it_is_stopped_ends_too(trials):
    asked, calls = [], []

    async def ask_model():
        try:
            while True:
                asked.append(1)
                await asyncio.sleep(0.01)
        finally:
            if len(calls) < 2:
                asyncio.create_task(ask_model())

    async def agent(task):
        calls.append(1)
        if len(calls) == 1:
            asyncio.create_task(ask_model())
            await asyncio.sleep(600)
        await asyncio.sleep(2)
        before = len(asked)
        await asyncio.sleep(0.5)
        assert len(asked) == before
        return REPORT
    assert healthy(trials(agent, 2, wall=[2, 60])[1])


def test_a_cut_off_trial_that_left_nothing_behind_needs_no_note(trials, patient):
    calls = []

    async def agent(task):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.gather(asyncio.sleep(600), asyncio.sleep(600))
        return REPORT
    second = trials(agent, 2, wall=[2, 60])[1]
    assert healthy(second) and not events(second, "earlier_tasks_asked_to_stop") and not events(second, "runner_replaced")
    assert not events(second, "earlier_work_running")


def test_after_an_error_of_the_agent_its_other_tasks_run_on_and_every_later_trial_names_them(trials, patient):
    """As in ``gather(a(), b())``: ``a`` fails, and ``b`` goes on. Nobody can tell ``b`` from the task of a client the agent keeps."""
    beats, calls = [], []

    async def forgotten():
        while True:
            beats.append(1)
            await asyncio.sleep(0.01)

    async def fails():
        await asyncio.sleep(0.05)
        raise ValueError("one branch failed")

    async def agent(task):
        calls.append(1)
        if len(calls) == 1:
            await asyncio.gather(fails(), forgotten())
        before = len(beats)
        await asyncio.sleep(0.5)
        assert len(beats) > before
        return REPORT
    first, second, third = trials(agent, 3)
    assert events(first, "agent_failed")[0]["message"] == "one branch failed" and events(first, "earlier_work_running") == []
    for envelope in (second, third):
        assert healthy(envelope) and events(envelope, "earlier_tasks_asked_to_stop") == []
        [running] = events(envelope, "earlier_work_running")
        assert running["number"] == 1 and running["asked_to_stop"] == 0 and running["tasks"][0].endswith("forgotten")
        assert "not counted" in running["note"]


def test_a_client_opened_in_a_trial_that_failed_works_in_the_later_ones(trials, patient):
    kept = {}

    async def reader(questions):
        while True:
            answer = await questions.get()
            answer.set_result("pong")

    async def agent(task):
        first = not kept
        if first:
            kept["questions"] = asyncio.Queue()
            kept["reader"] = asyncio.create_task(reader(kept["questions"]))
        answer = asyncio.get_running_loop().create_future()
        kept["questions"].put_nowait(answer)
        assert await asyncio.wait_for(answer, 20) == "pong"
        if first:
            raise ValueError("one bad answer")
        return REPORT
    first, *later = trials(agent, 4)
    assert events(first, "agent_failed")[0]["message"] == "one bad answer"
    assert all(healthy(envelope) and events(envelope, "earlier_work_running") for envelope in later)


def test_a_task_that_does_not_listen_is_said_to_be_running_still(trials, patient):
    calls, end = [], []

    async def deaf():
        while not end:
            try:
                await asyncio.sleep(0.01)
            except BaseException:                                              # the usual mistake: a bare except in a retry loop
                pass

    async def agent(task):
        calls.append(1)
        if len(calls) == 1:
            asyncio.create_task(deaf())
            await asyncio.sleep(600)
        return REPORT
    first, second, third = trials(agent, 3, wall=[2, 60, 60])
    end.append(1)
    assert events(first, "earlier_work_running") == []
    for envelope in (second, third):
        [running] = events(envelope, "earlier_work_running")
        assert healthy(envelope) and running["number"] == running["asked_to_stop"] == 1 and running["tasks"][0].endswith("deaf")
        [note] = events(envelope, "earlier_tasks_asked_to_stop")
        assert "were stopped" not in str(note) and "not counted" in running["note"]


def test_after_a_normal_end_leftover_tasks_run_on_and_the_next_trial_says_so(trials):
    beats, before = [], []

    async def heartbeat():
        while True:
            beats.append(1)
            await asyncio.sleep(0.01)

    async def agent(task):
        if not beats:
            asyncio.create_task(heartbeat())
        before.append(len(beats))
        await asyncio.sleep(0.2)
        return REPORT
    first, second = trials(agent, 2)
    assert healthy(first) and healthy(second) and not events(second, "earlier_tasks_asked_to_stop") and len(beats) > before[1] + 2
    [running] = events(second, "earlier_work_running")
    assert running["number"] == 1 and running["asked_to_stop"] == 0 and running["tasks"][0].endswith("heartbeat")
    assert events(first, "earlier_work_running") == [] and "normal" in running["note"]


# -- a helper of another agent, noticed only when it has run --------------------------------------------------------------------------

LATE = """
import time
def agent(task):
    name = "faultlab_test_" + "tools"
    helper = __import__(name)
    if helper.NAME == "SLOW":
        time.sleep(600)
    return {report}
"""


@pytest.mark.parametrize("slow", [False, True])
def test_a_trial_that_ran_another_agents_helper_does_not_count(trials, tmp_path, clean_imports, slow):
    """The names are put together while the agent runs, so nothing shows it before. ``b`` runs first and gets the file of ``a``."""
    for folder in "ab":
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "faultlab_test_tools.py").write_text(f"NAME = {'SLOW' if slow else folder!r}\nWHERE = {folder!r}\n")
        (tmp_path / folder / "my_agent.py").write_text(LATE.replace("{report}", json.dumps(REPORT)))
    load_agent(f"{tmp_path / 'a' / 'my_agent.py'}:agent")
    envelopes = trials(f"{tmp_path / 'b' / 'my_agent.py'}:agent", 3, wall=[3 if slow else 60, 60, 60], settings=None)
    assert sys.modules["faultlab_test_tools"].WHERE == "a"
    for envelope in envelopes:                                                 # the later ones do not even start: nothing is spent on them
        [failure] = events(envelope, "agent_failed")
        assert envelope.attempt.terminal_reason == "ADAPTER_ERROR:AgentError" and envelope.outcome.execution == "INFRA_ERROR"
        assert "a/faultlab_test_tools.py" in failure["message"] and "b/faultlab_test_tools.py" in failure["message"]
        assert "two separate commands" in failure["message"] and str(tmp_path) not in envelope.model_dump_json()


OWN_SOURCE = """
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
{top}
def agent(task):
    {late}
    print("ran", faultlab_test_tools.WHERE)
    return {report}
"""
FIRST, LAST = "sys.path.insert(0, os.path.join(HERE, {!r}))", "sys.path.append(os.path.join(HERE, {!r}))"
ONCE = "os.path.join(HERE, {0!r}) in sys.path or sys.path.insert(0, os.path.join(HERE, {0!r}))"
FOR_A_MOMENT = FIRST + "; import faultlab_test_tools; del sys.path[0]"


def two_projects(tmp_path, step, late, agent="my_agent.py", source="src", helper="WHERE = {!r}\n", **more):
    """Two agents that each open a folder of their own to their imports, as very many scripts do; the targets to load."""
    step = step.format(source) + "; import faultlab_test_tools"
    for folder in "ab":
        files = {agent: OWN_SOURCE.format(top="" if late else step, late=step if late else "pass", report=json.dumps(REPORT)),
                 "src/faultlab_test_tools.py": helper.format(folder), **{name: text.format(folder) for name, text in more.items()}}
        for name, text in files.items():
            (tmp_path / folder / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / folder / name).write_text(text)
    return [f"{tmp_path / folder / agent}:agent" for folder in "ab"]


@pytest.mark.parametrize("late", [False, True], ids=["at the top", "while it runs"])
@pytest.mark.parametrize("step,place", [
    (FIRST, {}), (LAST, {}), (FOR_A_MOMENT, {}),
    (FIRST, {"agent": "agents/my_agent.py", "source": "../src"}), (LAST, {"agent": "agents/my_agent.py", "source": "../src"}),
], ids=["insert", "append", "for a moment", "insert beside", "append beside"])
def test_two_agents_that_open_their_own_src_never_share_a_helper(trials, tmp_path, clean_imports, capsys, step, place, late):
    a, b = two_projects(tmp_path, step, late, **place)
    a, refused = load_agent(a), None
    try:
        b = load_agent(b)
    except AgentLoadError as error:
        refused = str(error)
    assert late or refused, "at the top it shows at loading"
    assert all(healthy(envelope) for envelope in trials(a, 2))
    if refused is None:
        for envelope in trials(b, 2):
            [failure] = events(envelope, "agent_failed")
            assert failure["error_type"] == "WrongHelperFile" and envelope.outcome.execution == "INFRA_ERROR"
            assert "a/src/faultlab_test_tools.py" in failure["message"] and "b/src/faultlab_test_tools.py" in failure["message"]
            assert str(tmp_path) not in envelope.model_dump_json()
    else:
        assert "a/src/faultlab_test_tools.py" in refused and "src/faultlab_test_tools.py" in refused and "two separate commands" in refused
    assert all(healthy(envelope) for envelope in trials(a, 1)) and "ran b" not in capsys.readouterr().out


def test_a_difference_behind_an_equal_helper_is_noticed(tmp_path, clean_imports):
    a, b = two_projects(tmp_path, FIRST, False, helper="from faultlab_test_deep import WHERE\n", **{"src/faultlab_test_deep.py": "WHERE = {!r}\n"})
    load_agent(a)
    with pytest.raises(AgentLoadError, match="may import faultlab_test_deep"):
        load_agent(b)


@pytest.mark.parametrize("late", [False, True], ids=["at the top", "while it runs"])
@pytest.mark.parametrize("step", [FIRST, LAST, ONCE])
def test_two_agents_may_use_one_shared_folder_outside_their_own(trials, tmp_path, clean_imports, step, late):
    a, b = two_projects(tmp_path, step, late, source="../shared")
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "faultlab_test_tools.py").write_text("import os\nWHERE = os.path.dirname(__file__)\n")
    a, b = load_agent(a), load_agent(b)
    for adapter in (a, b, a):
        assert all(healthy(envelope) for envelope in trials(adapter, 2))


def test_a_refused_agent_leaves_nothing_for_the_one_that_stays(trials, tmp_path, clean_imports, capsys):
    """``b`` puts its folder first and imports another helper before it is refused; ``a`` imports that name later."""
    more = {"src/faultlab_test_more.py": "WHERE = 'more of {}'\n"}
    a, b = two_projects(tmp_path, FIRST, False, **more)
    for target, old, new in ((a, "    pass", "    import faultlab_test_more; print(faultlab_test_more.WHERE)"),
                             (b, "import faultlab_test_tools", "import faultlab_test_more, faultlab_test_tools")):
        path = Path(target.rpartition(":")[0])
        path.write_text(path.read_text().replace(old, new))
    a, before = load_agent(a), list(sys.path)
    with pytest.raises(AgentLoadError):
        load_agent(b)
    assert sys.path == before and "faultlab_test_more" not in sys.modules
    assert healthy(trials(a, 1)[0]) and "more of a" in capsys.readouterr().out


def test_a_helper_edited_after_loading_a_function_is_named(trials, tmp_path, clean_imports):
    """Python reads it only in the first trial; the identity holds what it was at loading."""
    (tmp_path / "faultlab_test_tools.py").write_text("NAME = 1\n")
    (tmp_path / "faultlab_test_agent.py").write_text(f"def agent(task):\n    import faultlab_test_tools\n    return {json.dumps(REPORT)}\n")
    sys.path.insert(0, str(tmp_path))
    from faultlab_test_agent import agent
    adapter = load_agent(agent)
    assert healthy(trials(adapter, 1)[0])
    del sys.modules["faultlab_test_tools"]
    adapter = load_agent(agent)
    (tmp_path / "faultlab_test_tools.py").write_text("NAME = 2\n")
    [failure] = events(trials(adapter, 1)[0], "agent_failed")
    assert "has changed since" in failure["message"]


# -- what is left over from an earlier trial ------------------------------------------------------------------------------------------

def test_work_left_over_cannot_use_its_old_tools_and_does_not_harm_the_next_trial(trials):
    go, late = [], []

    async def straggler(task, order):
        await order.wait()
        try:
            await task.call_async("update_order")
        except TrialOver as error:
            late.append(str(error))

    async def agent(task):
        if not go:
            go.append(asyncio.Event())
            go.append(asyncio.create_task(straggler(task, go[0])))
            await asyncio.sleep(0)
        else:
            go[0].set()
            await go[1]
            assert (await task.call_async("get_order"))["ok"]
        return REPORT
    first, second = trials(agent, 2)
    assert healthy(first) and healthy(second) and len(late) == 1 and "changed nothing" in late[0]
    assert [call["tool"] for call in second.source_facts["calls"]] == ["get_order"] and first.source_facts["calls"] == []


def test_work_left_over_cannot_act_through_the_tools_of_the_next_trial(trials):
    now, late = {}, []

    async def straggler(order):
        await order.wait()
        for _ in range(3):
            try:
                await now["task"].call_async("update_order")
            except RuntimeError as error:
                late.append(str(error))

    async def agent(task):
        now["task"] = task
        if "work" not in now:
            now["order"] = asyncio.Event()
            now["work"] = asyncio.create_task(straggler(now["order"]))
        else:
            now["order"].set()
            await now["work"]
            await task.call_async("get_order")
        return REPORT
    first, second = trials(agent, 2)
    assert healthy(first) and healthy(second) and len(late) == 3 and "earlier trial" in late[0]
    assert [call["tool"] for call in second.source_facts["calls"]] == ["get_order"]
    assert [(item["tool"], item["error_code"]) for item in events(second, "call_refused")] == [("update_order", "EARLIER_TRIAL")]


def test_a_lasting_tool_server_with_old_tools_is_named_in_the_trial_that_waits_for_it(trials):
    kept = {}

    async def serve(tools):
        while True:
            answer = await kept["queue"].get()
            try:
                answer.set_result(await tools[0].call_async())
            except Exception as error:
                answer.set_exception(error)

    async def agent(task):
        if not kept:
            kept["queue"] = asyncio.Queue()
            kept["server"] = asyncio.create_task(serve(task.tools))
        answer = asyncio.get_running_loop().create_future()
        kept["queue"].put_nowait(answer)
        await answer
        return REPORT
    first, second = trials(agent, 2, wall=[60, 3])
    assert healthy(first) and second.attempt.terminal_reason == "WALL_CAP_REACHED"
    assert [(item["tool"], item["error_code"]) for item in events(second, "call_refused")] == [("get_order", "EARLIER_TRIAL")]


def test_work_left_over_that_asks_the_program_to_exit_does_not_stop_the_next_trial(trials):
    count = []

    async def leave():
        raise SystemExit(3)

    async def agent(task):
        count.append(1)
        if len(count) == 1:
            asyncio.get_running_loop().call_later(0.01, lambda: asyncio.ensure_future(leave()))
        return REPORT
    first, second = trials(agent, 2)
    assert healthy(first) and second.outcome.execution != "STOPPED"


@pytest.mark.parametrize("how", ["def", "async def", "in a pool", "swallowed"])
def test_a_tool_kept_from_an_earlier_trial_ends_the_trial_at_once_with_the_reason(trials, how):
    kept, blocked = [], threading.Event()

    def agent(task):
        kept.extend([] if kept else task.tools)
        if how == "in a pool":
            with ThreadPoolExecutor(1) as pool:
                pool.submit(kept[0]).result()
        elif how == "swallowed":
            try:
                kept[0]()
            except BaseException:
                blocked.wait(20)                                              # the trial must not wait for this
        else:
            kept[0]()
        return REPORT

    async def async_agent(task):
        kept.extend([] if kept else task.tools)
        await kept[0].call_async()
        return REPORT
    started = time.monotonic()
    first, second = trials(async_agent if how == "async def" else agent, 2, wall=20)
    assert healthy(first) and time.monotonic() - started < 300
    blocked.set()
    [failure] = events(second, "agent_failed")
    assert "belongs to an earlier trial" in failure["message"] and "you are given now" in failure["message"]
    assert failure["where"].startswith("test_own_agent_many_trials.py, line ")
    assert second.attempt.terminal_reason.startswith("AGENT_ERROR:TrialOver (") and second.source_facts["calls"] == []
