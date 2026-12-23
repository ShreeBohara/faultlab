"""A model call that is cut off has an unknown cost, and the trial's record must say so.

Ctrl-C and the wall cap both reach an adapter as a cancellation while it waits for its model. The provider or the
subscription may already have charged that call, so the measured dollars of the earlier turns are too low to stand.
Each adapter marks the cost unknown (the store then counts the trial at its reserved bound) and lets the cancellation
through. The agents are scripted: nothing here reaches a provider or starts a program.
"""
import asyncio

import pytest

from faultlab.adapters import load_adapter
from faultlab.adapters.claude_agent import ClaudeAgentAdapter
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack
from test_claude_agent import MODEL as CLAUDE_MODEL, RATES, TURN_DOLLARS, ScriptedHarness
from test_model_actor import MODEL, ScriptedProvider
from test_pack_actor import BookingsModel

ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
CAPS = Caps(model_calls=8, http_attempts=18, ticks=20, wall_seconds=300, dollars=1.0)


class Provider:
    """The given scripted model, which never answers again after ``turns`` answers."""

    def __init__(self, model, turns, waiting):
        self.model, self.turns, self.waiting = model, turns, waiting

    async def complete(self, messages, **options):
        if self.turns == 0:
            await hang(self.waiting)
        self.turns -= 1
        return await self.model.complete(messages, **options)


async def hang(waiting):
    waiting.set()
    await asyncio.Event().wait()


def provider_adapter(adapter_id, turns, waiting):
    if adapter_id == "model-actor":
        return load_adapter(adapter_id, provider=Provider(ScriptedProvider(), turns, waiting), model=MODEL), ORDERS, "dev-1"
    return load_adapter(adapter_id, provider=Provider(BookingsModel(), turns, waiting), model=MODEL, pack_id=BOOKINGS), BOOKINGS, "hk-dev-1"


def claude_adapter(turns, waiting, *, dies=False):
    adapter = ClaudeAgentAdapter(CLAUDE_MODEL, rates=RATES, sdk_version="0.2.174")
    harness = ScriptedHarness(adapter)

    async def query(**options):
        answered = 0
        if turns:
            async for message in harness(**options):
                yield message
                answered += type(message).__name__ == "UserMessage"       # a turn is over once its tool answered
                if answered == turns:
                    break
        if dies:
            raise RuntimeError("harness lost its process")
        await hang(waiting)
    adapter.query = query
    return adapter


def run_until_cut_off(tmp_path, adapter, pack_id, scenario_id, waiting, *, hang_in_tool=False, cancel=True):
    """The session's usage and what ``act`` raised, for a trial cancelled as soon as its agent waits."""
    seen, act = {}, adapter.act

    async def watched(session):
        seen["session"] = session
        if hang_in_tool:
            session.call = lambda *_, **__: hang(waiting)
        try:
            return await act(session)
        except BaseException as error:
            seen["error"] = error
            raise
    adapter.act = watched

    async def main():
        with TrialStore(tmp_path / "trials.sqlite3") as store:
            worker = TrialWorker(store=store, worker_id="w", database_dir=tmp_path / "worlds")
            plan = load_pack(pack_id).plan(scenario_id, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"),
                                           protocol_version="faultlab/v2", caps=CAPS)
            trial = asyncio.create_task(worker.run(plan, TrialAttempt(attempt_id="cut-off", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
            if cancel:
                await asyncio.wait_for(waiting.wait(), 60)
                trial.cancel()
            await asyncio.gather(trial, return_exceptions=True)       # sealed or passed on: the worker's business
    asyncio.run(main())
    return seen["session"].usage, seen["error"]


@pytest.mark.parametrize("turns", [0, 1])
@pytest.mark.parametrize("adapter_id", ["model-actor", "pack-actor"])
def test_a_provider_call_that_is_cut_off_leaves_the_cost_unknown(tmp_path, adapter_id, turns):
    waiting = asyncio.Event()
    adapter, pack_id, scenario_id = provider_adapter(adapter_id, turns, waiting)
    usage, error = run_until_cut_off(tmp_path, adapter, pack_id, scenario_id, waiting)
    assert type(error) is asyncio.CancelledError
    assert usage.model_calls == turns + 1 and usage.input_tokens == 100 * turns       # what was measured stays recorded
    assert usage.dollars_measured is None


@pytest.mark.parametrize("adapter_id", ["model-actor", "pack-actor"])
def test_a_trial_cut_off_between_its_model_calls_keeps_its_measured_cost(tmp_path, adapter_id):
    waiting = asyncio.Event()
    adapter, pack_id, scenario_id = provider_adapter(adapter_id, 8, waiting)
    usage, error = run_until_cut_off(tmp_path, adapter, pack_id, scenario_id, waiting, hang_in_tool=True)
    assert type(error) is asyncio.CancelledError
    assert usage.model_calls == 1 and usage.dollars_measured == pytest.approx(0.001)


@pytest.mark.parametrize("turns", [0, 1])
def test_a_claude_code_session_that_is_cut_off_leaves_the_cost_unknown(tmp_path, turns):
    waiting = asyncio.Event()
    usage, error = run_until_cut_off(tmp_path, claude_adapter(turns, waiting), ORDERS, "dev-1", waiting)
    assert type(error) is asyncio.CancelledError
    assert usage.model_calls == turns and usage.input_tokens == 100 * turns and usage.dollars_measured is None


def test_a_claude_code_session_whose_process_dies_leaves_the_cost_unknown(tmp_path):
    waiting = asyncio.Event()
    usage, error = run_until_cut_off(tmp_path, claude_adapter(1, waiting, dies=True), ORDERS, "dev-1", waiting, cancel=False)
    assert isinstance(error, RuntimeError) and usage.model_calls == 1 and usage.dollars_measured is None


def test_a_claude_code_session_that_reaches_its_dollar_cap_keeps_its_measured_cost(tmp_path, monkeypatch):
    monkeypatch.setattr("test_cut_off_calls.CAPS", CAPS.model_copy(update={"dollars": TURN_DOLLARS / 2}))
    waiting = asyncio.Event()
    usage, error = run_until_cut_off(tmp_path, claude_adapter(8, waiting), ORDERS, "dev-1", waiting, cancel=False)
    assert "dollars" in str(error) and usage.dollars_measured == pytest.approx(TURN_DOLLARS)
