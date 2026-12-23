"""One Ctrl-C seals the current trial as STOPPED and starts no other, whatever the adapter does with it."""
import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest

from faultlab import __main__ as cli
from faultlab.adapters import registry
from faultlab.adapters.base import AdapterSpec
from faultlab.adapters.reference import PACK_ID, ReferenceOrdersAdapter
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, validate_structure
from faultlab.lab import TrialStore, TrialWorker, Verdict, run_batch, schedule
from faultlab.packs import load_pack

ROOT = Path(__file__).resolve().parents[3]
CAPS = Caps(model_calls=8, http_attempts=18, ticks=20, wall_seconds=30, dollars=0.0)


class ScriptedAdapter(ReferenceOrdersAdapter):
    """The reference agent, except in its second trial, where it does ``second``. Counts the trials it was started for."""
    spec = AdapterSpec(adapter_id="scripted", version="1", packs=[PACK_ID])

    second = None

    def __init__(self, second=None):
        self.started = 0
        if second is not None:
            self.second = second

    async def act(self, session):
        self.started += 1
        if self.started != 2 or self.second is None:
            return await super().act(session)
        return await self.second(super().act, session)


class WaitingAdapter(ScriptedAdapter):
    """Waits in its second trial, as for a slow model, after telling the test (FAULTLAB_TEST_MARKER) that it is waiting."""
    spec = AdapterSpec(adapter_id="waiting", version="1", packs=[PACK_ID])

    @staticmethod
    async def second(act, session):
        Path(os.environ["FAULTLAB_TEST_MARKER"]).write_text("waiting")
        await asyncio.sleep(60)


async def interrupts_without_awaiting(act, session):
    """Ctrl-C arrives while an agent that never gives control back to the event loop is at work."""
    os.kill(os.getpid(), signal.SIGINT)
    return await act(session)


class SynchronousAdapter(ScriptedAdapter):
    spec = AdapterSpec(adapter_id="synchronous", version="1", packs=[PACK_ID])
    second = staticmethod(interrupts_without_awaiting)


@pytest.fixture
def sigint():
    """Python's own Ctrl-C handler, even when the test run was started with SIGINT ignored (a background job)."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, previous)


def command(tmp_path, adapter_id):
    return ["run", "--store", str(tmp_path / "trials.sqlite3"), "--pack", PACK_ID, "--adapter", adapter_id, "--referee", "legacy", "--json",
            "--scenario", "dev-1", "--scenario", "dev-5", "--k", "2"]


def check_interrupted(tmp_path, code, out, err):
    """The command's answer and the store after a Ctrl-C in the second of four trials."""
    assert code == 130
    assert err.strip().splitlines() == ["Interrupted: 2 of 4 trials ran, 2 left"]
    summary = json.loads(out)
    assert [(t["execution"], t["task"], t["reason"]) for t in summary["trials"]] == [
        ("COMPLETED", "COMPLETED", None), ("STOPPED", None, "TASK_CANCELLED")]
    assert summary["planned"] == 4 and summary["stopped"]["reason"] == "INTERRUPTED"
    assert [(t["scenario_id"], t["lifecycle"], t["reason"]) for t in summary["not_run"]] == [
        ("dev-1", "READY", "INTERRUPTED"), ("dev-5", "READY", "INTERRUPTED")]
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        attempts = store.attempts(batch_id=summary["batch_id"])
        assert [a.lifecycle for a in attempts] == ["TERMINAL", "TERMINAL", "READY", "READY"]
        assert all(a.started_at is None for a in attempts[2:])
        for envelope in store.envelopes():
            validate_structure(envelope.model_dump(mode="json"))
        assert store.claim("a-later-worker", batch_id=summary["batch_id"]).attempt_id == attempts[2].attempt_id


def test_ctrl_c_on_the_run_command(tmp_path):
    marker = tmp_path / "waiting"
    program = ("import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler); "
               f"sys.path[:0] = {[str(ROOT), str(ROOT / 'backend'), str(Path(__file__).parent)]!r}; "
               f"from faultlab.adapters import registry; registry.ADAPTERS['waiting'] = ({Path(__file__).stem!r}, 'WaitingAdapter'); "
               "from faultlab.__main__ import main; raise SystemExit(main(sys.argv[1:]))")
    process = subprocess.Popen([sys.executable, "-c", program, *command(tmp_path, "waiting")], text=True, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env={**os.environ, "FAULTLAB_TEST_MARKER": str(marker)})
    try:
        deadline = time.monotonic() + 90                       # a loaded machine; normally a second or two
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists(), process.communicate(timeout=5) if process.poll() is not None else "the second trial never started"
        process.send_signal(signal.SIGINT)                     # one Ctrl-C
        out, err = process.communicate(timeout=50)             # well before the adapter's own 60 seconds are over
    finally:
        process.kill()
        process.wait()
    check_interrupted(tmp_path, process.returncode, out, err)


def test_ctrl_c_during_an_agent_that_never_awaits(tmp_path, capsys, monkeypatch, sigint):
    monkeypatch.setitem(registry.ADAPTERS, "synchronous", (__name__, "SynchronousAdapter"))
    code = cli.main(command(tmp_path, "synchronous"))
    out, err = capsys.readouterr()
    check_interrupted(tmp_path, code, out, err)


# -- the worker, for every caller's loop --------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        yield store


def batch_of_three(store, adapter, caps=CAPS):
    plan = load_pack(PACK_ID).plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="t", caps=caps)
    return schedule(store, [plan.model_copy(update={"repetition": plan.repetition.model_copy(update={"k": 3})})], name="three").batch_id


def drive(store, tmp_path, adapter, *, caps=CAPS, referee=None):
    worker = TrialWorker(store=store, database_dir=tmp_path / "worlds", referee=referee)
    return asyncio.run(run_batch(store, batch_of_three(store, adapter, caps), worker, adapter))


def endings(store):
    return [(e.outcome.execution, e.attempt.terminal_reason) for e in store.envelopes()]


async def interrupted(run, how, waiting):
    """Runs a batch that is stopped while its adapter waits: by a real Ctrl-C, or by somebody's own program that cancels its task."""
    batch = asyncio.current_task() if how == "Ctrl-C" else asyncio.create_task(run())

    async def stop():
        await waiting.wait()
        os.kill(os.getpid(), signal.SIGINT) if how == "Ctrl-C" else batch.cancel()
    stopper = asyncio.create_task(stop())
    try:
        await (run() if how == "Ctrl-C" else batch)
    finally:
        await stopper


def stopped(store, tmp_path, second, how, seconds=30):
    """A batch of three whose second trial is stopped while it is in ``second(act, session, waiting)``."""
    waiting = asyncio.Event()

    async def acts(act, session):
        return await second(act, session, waiting)
    adapter = ScriptedAdapter(acts)
    worker = TrialWorker(store=store, database_dir=tmp_path / "worlds")
    batch_id = batch_of_three(store, adapter)
    with pytest.raises(KeyboardInterrupt if how == "Ctrl-C" else asyncio.CancelledError) as caught:
        asyncio.run(asyncio.wait_for(interrupted(lambda: run_batch(store, batch_id, worker, adapter), how, waiting), seconds))
    assert "sealed as STOPPED" in str(caught.value.__context__ if how == "Ctrl-C" else caught.value)
    return adapter


@pytest.mark.parametrize("swallows", [False, True], ids=["lets it through", "swallows it"])
@pytest.mark.parametrize("how", ["Ctrl-C", "cancelled from outside"])
def test_a_stop_ends_the_batch_whatever_the_adapter_makes_of_it(store, tmp_path, sigint, how, swallows):
    async def waits(act, session, waiting):
        waiting.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            if not swallows:
                raise
            return await act(session)

    adapter = stopped(store, tmp_path, waits, how)
    assert endings(store) == [("PENDING_EVIDENCE", None), ("STOPPED", "TASK_CANCELLED")] and adapter.started == 2
    assert [a.lifecycle for a in store.attempts()] == ["TERMINAL", "TERMINAL", "READY"]


@pytest.mark.parametrize("how", ["Ctrl-C", "cancelled from outside"])
def test_a_stop_waits_until_the_adapter_has_closed_and_counted_its_call(store, tmp_path, sigint, how):
    closed = []

    async def pays(act, session, waiting):
        waiting.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:                          # as the model adapters do: the call may have been charged
            await asyncio.sleep(0.2)
            session.model_call(input_tokens=11, output_tokens=7, dollars=None)
            closed.append(len(store.envelopes()))
            raise

    stopped(store, tmp_path, pays, how)
    assert closed == [1]                                        # closed before its trial was sealed
    cost = store.envelopes()[1].outcome.cost
    assert (cost.model_calls, cost.input_tokens, cost.output_tokens, cost.dollars_measured) == (1, 11, 7, None)
    assert endings(store)[1] == ("STOPPED", "TASK_CANCELLED")


@pytest.mark.parametrize("swallows", [False, True])
def test_an_agent_that_cancels_itself_stops_nobody_else(store, tmp_path, swallows):
    async def cancels_itself(act, session):
        asyncio.current_task().cancel()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            if not swallows:
                raise
        return await act(session)

    adapter = ScriptedAdapter(cancels_itself)
    assert len(drive(store, tmp_path, adapter)) == adapter.started == 3
    own = ("PENDING_EVIDENCE", None) if swallows else ("INFRA_ERROR", "ADAPTER_ERROR:CancelledError")
    assert endings(store) == [("PENDING_EVIDENCE", None), own, ("PENDING_EVIDENCE", None)]


def test_a_cancellation_inside_the_adapter_is_its_own_failure_and_the_batch_goes_on(store, tmp_path):
    async def leaks(act, session):
        inner = asyncio.create_task(asyncio.sleep(60))
        await asyncio.sleep(0)
        inner.cancel()
        await inner

    assert len(drive(store, tmp_path, ScriptedAdapter(leaks))) == 3
    assert endings(store)[1] == ("INFRA_ERROR", "ADAPTER_ERROR:CancelledError")


def test_the_wall_cap_is_not_a_stop(store, tmp_path):
    async def waits(act, session):
        await asyncio.sleep(60)

    # Only the second trial awaits, so only it can reach the cap.
    assert len(drive(store, tmp_path, ScriptedAdapter(waits), caps=CAPS.model_copy(update={"wall_seconds": 0.05}))) == 3
    assert endings(store) == [("PENDING_EVIDENCE", None), ("PENDING_EVIDENCE", "WALL_CAP_REACHED"), ("PENDING_EVIDENCE", None)]


def test_a_stop_while_a_trial_is_claimed_seals_it_before_the_agent_acts(store, tmp_path, monkeypatch):
    claim, claims = store.claim, []

    def claim_and_interrupt(*args, **kwargs):
        claims.append(claim(*args, **kwargs))
        if len(claims) == 2:
            asyncio.current_task().cancel()
        return claims[-1]

    monkeypatch.setattr(store, "claim", claim_and_interrupt)
    adapter = ScriptedAdapter()
    with pytest.raises(asyncio.CancelledError):
        drive(store, tmp_path, adapter)
    assert endings(store) == [("PENDING_EVIDENCE", None), ("STOPPED", "TASK_CANCELLED")]
    assert adapter.started == 1 and len(store.attempts(lifecycle="READY")) == 1


def test_a_stop_while_a_finished_trial_is_scored_keeps_its_result(store, tmp_path):
    class InterruptedReferee:
        def score(self, envelope, context):
            asyncio.current_task().cancel()
            return Verdict(task="COMPLETED")

    adapter = ScriptedAdapter()
    with pytest.raises(asyncio.CancelledError, match="sealed as COMPLETED"):
        drive(store, tmp_path, adapter, referee=InterruptedReferee())
    assert endings(store) == [("COMPLETED", None)] and adapter.started == 1 and len(store.attempts(lifecycle="READY")) == 2


def test_ctrl_c_stops_a_repair_study(store, tmp_path, sigint):
    from faultlab.research import RepairStudy, RepairStudyDesign, ScriptedMechanic
    adapter, mechanic = ScriptedAdapter(interrupts_without_awaiting), ScriptedMechanic([])
    study = RepairStudy(store=store, design=RepairStudyDesign(source_controls=3, healthy_controls=2, caps=CAPS), adapter_factory=lambda policy: adapter,
                        mechanic=mechanic, out_dir=tmp_path / "out", worlds_dir=tmp_path / "worlds")
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(study.run())
    assert endings(store) == [("PENDING_EVIDENCE", None), ("STOPPED", "TASK_CANCELLED")] and adapter.started == 2
    assert [a.lifecycle for a in store.attempts()] == ["TERMINAL", "TERMINAL", "READY"]      # the first stage; no other was scheduled
    assert mechanic.calls == []
