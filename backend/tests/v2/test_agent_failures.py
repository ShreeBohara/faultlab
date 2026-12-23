"""What the record says when the agent under test fails: whose failure it was, what is missing and why; and the batch goes on."""
import asyncio
import os
from pathlib import Path
import sys
import time

import pytest

from faultlab.adapters import load_adapter
from faultlab.adapters.base import AdapterSpec, BaseAdapter
from faultlab.agents import load_agent
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, validate_structure
from faultlab.lab import TrialStore, TrialWorker, run_batch, schedule
from faultlab.lab.session import AgentError
from faultlab.lab.worker import OTHER_AGENTS_FILE
from faultlab.packs import load_pack
from faultlab.referee.bookings import BookingsReferee
from faultlab.referee.legacy import LegacyOrdersReferee

ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
CASE = {ORDERS: "dev-1", BOOKINGS: "hk-dev-1"}
REFEREE = {ORDERS: LegacyOrdersReferee, BOOKINGS: BookingsReferee}
CORRECT = {ORDERS: "reference-orders", BOOKINGS: "reference-bookings"}
SECRET = "sk-" + "a1b2" * 6


@pytest.fixture
def store(tmp_path):
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        yield store


def trials(store, adapter, pack_id=ORDERS, count=1, referee=True, worlds=None, **caps):
    """The sealed records of ``count`` trials of one case, in one batch."""
    caps = Caps(**{"http_attempts": 18, "model_calls": 8, "dollars": 0.0, "wall_seconds": 60, **caps})
    plan = load_pack(pack_id).plan(CASE[pack_id], agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="t", caps=caps)
    batch = schedule(store, [plan.model_copy(update={"repetition": plan.repetition.model_copy(update={"k": count})})], name="t")
    worker = TrialWorker(store=store, database_dir=worlds, referee=REFEREE[pack_id]() if referee is True else referee)
    asyncio.run(run_batch(store, batch.batch_id, worker, adapter))
    envelopes = store.envelopes()
    for envelope in envelopes:
        validate_structure(envelope)
    return envelopes


class Scripted(BaseAdapter):
    """Does what the test says in one trial, and what the correct built-in agent does in every other."""
    spec = AdapterSpec(adapter_id="scripted", version="1", packs=[ORDERS, BOOKINGS])

    def __init__(self, act, pack_id=ORDERS, trial=0):
        self.how, self.trial, self.started, self.correct = act, trial, -1, load_adapter(CORRECT[pack_id])

    async def act(self, session):
        self.started += 1
        if self.started != self.trial:
            return await self.correct.act(session)
        return await self.how(self.correct.act, session)


def events(envelope, kind):
    return [event["payload"] for event in envelope.source_facts["events"] if event["kind"] == kind]


def ran(envelope):
    return envelope.source_facts["world"]["configuration"]


# -- the agent's own error ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("pack_id", CASE)
def test_a_crash_is_the_agents_failure_and_is_judged(store, pack_id):
    def agent(task):
        raise KeyError(f"price {SECRET}")
    [envelope] = trials(store, load_agent(agent), pack_id)
    assert envelope.outcome.execution == "COMPLETED" and envelope.outcome.evidence_completeness == "complete"
    assert envelope.outcome.task == "VIOLATION" and envelope.report.status == "ABSENT"        # no report: the fixed checks say so
    reason = envelope.attempt.terminal_reason
    assert reason.startswith("AGENT_ERROR:KeyError (test_agent_failures.py, line ") and "price" in reason
    [failure] = events(envelope, "agent_failed")
    assert failure["error_type"] == "KeyError" and failure["where"].startswith("test_agent_failures.py, line ")
    text = envelope.model_dump_json()
    assert SECRET not in text and "Traceback" not in text and str(Path(__file__).parent) not in text


@pytest.mark.parametrize("pack_id", CASE)
def test_what_the_agent_did_before_its_crash_is_judged(store, pack_id):
    """The crash comes after the write: the checks must see that write, not throw the trial away as infrastructure."""
    async def crashes_at_the_end(act, session):
        session.submit = lambda report: None                   # one built-in agent submits its report, the other returns it
        await act(session)
        raise AgentError("ValueError", "no idea how to report", where="agent.py, line 3")
    broken, correct = trials(store, Scripted(crashes_at_the_end, pack_id), pack_id, count=2)
    assert broken.attempt.terminal_reason == "AGENT_ERROR:ValueError (agent.py, line 3): no idea how to report"
    assert broken.source_facts["world_events"] and len(broken.source_facts["calls"]) == len(correct.source_facts["calls"])
    assert broken.outcome.execution == "COMPLETED" and broken.outcome.task == "VIOLATION" and broken.outcome.findings
    assert correct.outcome.task == "COMPLETED"


def test_a_crash_that_nobody_scored_waits_for_its_verdict(store):
    def agent(task):
        raise ValueError("x")
    [envelope] = trials(store, load_agent(agent), referee=None)
    assert envelope.outcome.execution == "PENDING_EVIDENCE" and envelope.outcome.task is None
    assert envelope.attempt.terminal_reason.startswith("AGENT_ERROR:ValueError") and ran(envelope)["scored_by"]["referee"] is None


def test_the_labs_own_failure_is_not_the_agents(store):
    async def breaks(act, session):
        raise RuntimeError(SECRET)
    first, second = trials(store, Scripted(breaks), count=2)
    assert (first.outcome.execution, first.attempt.terminal_reason) == ("INFRA_ERROR", "ADAPTER_ERROR:RuntimeError")
    assert SECRET not in first.model_dump_json() and second.outcome.task == "COMPLETED"


@pytest.fixture
def clean_imports():
    path, finders, modules = list(sys.path), list(sys.meta_path), set(sys.modules)
    yield
    sys.path[:], sys.meta_path[:] = path, finders
    for name in set(sys.modules) - modules:
        del sys.modules[name]


@pytest.mark.parametrize("end,counts", [
    ("return {}", False), ("raise ValueError('the wrong file')", False),        # it got the other agent's file, and may have crashed on it
    ("raise WrongHelperFile('mine')", True), ("raise ValueError('mine')", True)])      # its own file, its own mistake
def test_a_wrong_helper_file_and_a_crash_side_by_side(store, tmp_path, clean_imports, end, counts):
    """What the lab found about the files decides, not what the error is called."""
    for folder in "ab":
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "helper_of_two.py").write_text(f"WHERE = {folder!r}\n")
        (tmp_path / folder / "two_agent.py").write_text(
            "class WrongHelperFile(Exception): pass\ndef agent(task):\n    __import__('helper_of' + '_two')\n    " + end + "\n")
    if not counts:
        load_agent(f"{tmp_path / 'a' / 'two_agent.py'}:agent")
    first, second = trials(store, load_agent(f"{tmp_path / 'b' / 'two_agent.py'}:agent"), count=2)
    assert sys.modules["helper_of_two"].WHERE == ("b" if counts else "a")
    for envelope in (first, second):
        named = [failure["error_type"] for failure in events(envelope, "agent_failed")]
        if counts:
            kind = end.partition(" ")[2].partition("(")[0]
            assert envelope.outcome.execution == "COMPLETED" and envelope.outcome.task == "VIOLATION" and named == [kind]
            assert envelope.attempt.terminal_reason.startswith(f"AGENT_ERROR:{kind} (two_agent.py, line ")
        else:
            assert (envelope.outcome.execution, envelope.attempt.terminal_reason) == ("INFRA_ERROR", "ADAPTER_ERROR:AgentError")
            assert envelope.outcome.task is None and envelope.outcome.findings == [] and named[-1] == "WrongHelperFile"
            assert envelope.outcome.claims.status == "UNSCORED" and ran(envelope)["scored_by"] == {"referee": None, "oracle": None}
        assert (OTHER_AGENTS_FILE in envelope.source.notes) is not counts


# -- an agent that wants to end more than its own trial ---------------------------------------------------------------------

async def _raises_cancelled(act, session):
    raise asyncio.CancelledError


async def _cancels_itself(act, session):
    asyncio.current_task().cancel()
    await asyncio.sleep(60)


async def _exits(act, session):
    raise SystemExit(0)


@pytest.mark.parametrize("how,reason", [(_raises_cancelled, "CancelledError"), (_cancels_itself, "CancelledError"), (_exits, "SystemExit")],
                         ids=lambda value: getattr(value, "__name__", ""))
def test_an_agent_that_ends_itself_ends_its_own_trial_only(store, how, reason):
    first, second, third = trials(store, Scripted(how, trial=1), count=3)
    assert (second.outcome.execution, second.attempt.terminal_reason) == ("INFRA_ERROR", f"ADAPTER_ERROR:{reason}")
    assert first.outcome.task == third.outcome.task == "COMPLETED"


def test_a_users_own_agent_that_cancels_itself_failed_by_itself(store):
    async def agent(task):
        asyncio.current_task().cancel()
        await asyncio.sleep(60)
    for envelope in trials(store, load_agent(agent), count=2):
        assert envelope.outcome.execution == "COMPLETED" and envelope.outcome.task == "VIOLATION"
        assert envelope.attempt.terminal_reason.startswith("AGENT_ERROR:CancelledError (test_agent_failures.py, line ")


# -- what is missing, and why -------------------------------------------------------------------------------------------------

def _deep():
    value = []
    for _ in range(5000):
        value = [value]
    return value


@pytest.mark.parametrize("report", [{"overall": _deep()}, {"overall": object()}, {"overall": "x" * 9_000_000}], ids=["deep", "no JSON", "huge"])
def test_a_report_that_the_record_cannot_hold_ends_one_trial_and_says_why(store, report):
    async def slips_past_submit(act, session):
        session.report, session.report_submitted = report, True
    first, second = trials(store, Scripted(slips_past_submit), count=2)
    assert first.report.status == "ABSENT" and first.source_facts["report"] is None
    assert first.attempt.terminal_reason.startswith("AGENT_ERROR:ReportNotRecorded: The report is missing because the record cannot hold it: ")
    assert "REPORT_NOT_RECORDED" in first.source.notes and events(first, "agent_failed")[0]["error_type"] == "ReportNotRecorded"
    assert first.outcome.execution == "COMPLETED" and first.outcome.task == "VIOLATION" and second.outcome.task == "COMPLETED"


@pytest.mark.parametrize("value", [_deep(), float("nan"), {1, 2}, "\ud800", 10 ** 5000, b"\x00"],
                         ids=["deep", "nan", "set", "surrogate", "huge number", "bytes"])
def test_an_odd_report_of_an_own_agent_never_stops_the_batch(store, value):
    def agent(task):
        return {"overall": value}
    assert [envelope.outcome.task for envelope in trials(store, load_agent(agent, settings={"odd": True}), count=2)] == ["VIOLATION"] * 2


def test_model_use_that_was_not_reported_does_not_look_like_a_measured_zero(store):
    def silent(task):
        return {}

    def reports(task):
        task.record_usage(model_calls=1, input_tokens=5, output_tokens=5, dollars=0.0)
        return {}
    note = "MODEL_USE_NOT_REPORTED: the 0 model calls and tokens in the cost are not measured"
    [first] = trials(store, load_agent(silent))
    assert note in first.source.notes and first.source_facts["usage"]["model_use"] == "not_reported"
    assert first.outcome.cost.dollars_measured is None
    second = trials(store, load_agent(reports))[-1]
    assert note not in second.source.notes and second.source_facts["usage"]["model_use"] != "not_reported"
    third = trials(store, load_adapter("reference-orders"))[-1]
    assert note not in third.source.notes


# -- where the worlds are, and what the record names -------------------------------------------------------------------------------

def test_an_agent_that_changes_the_folder_does_not_move_the_worlds(tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(tmp_path)

    async def moves(act, session):
        os.chdir(elsewhere)
        return await act(session)
    with TrialStore("trials.sqlite3") as store:
        assert [e.outcome.task for e in trials(store, Scripted(moves), count=2)] == ["COMPLETED"] * 2
        assert TrialWorker(store=store, database_dir="w").database_dir == elsewhere / "w"
    assert list(elsewhere.iterdir()) == [] and list((tmp_path / "worlds").iterdir())


def test_the_record_names_the_helper_files_and_the_packages_of_an_own_agent(store, tmp_path):
    folder = tmp_path / "private-folder"
    (folder / "parts").mkdir(parents=True)
    (folder / "agent_x1.py").write_text("import pytest\ntry:\n    import some_vendor_sdk_x1\nexcept ImportError:\n    pass\n"
                                        "import helper_x1\nfrom parts import more_x1\ndef agent(task):\n    return {}\n")
    (folder / "helper_x1.py").write_text("A = 1\n")
    (folder / "parts" / "more_x1.py").write_text("B = 1\n")
    adapter = load_agent(f"{folder / 'agent_x1.py'}:agent")
    [envelope] = trials(store, adapter)
    files = ran(envelope)["agent_files"]
    assert files == dict(adapter.own_files) and {Path(name).name for name in files} >= {"helper_x1.py", "more_x1.py"}
    assert not any(Path(name).is_absolute() for name in files) and str(tmp_path) not in envelope.model_dump_json()
    versions = ran(envelope)["versions"]
    assert versions["pytest"] == pytest.__version__ and versions["some_vendor_sdk_x1"] is None
    assert {"python", "system", "sqlite", "faultlab", "effectsafe", "pydantic", "pydantic-core", "fastapi", "starlette"} <= set(versions)


def test_a_referee_that_fails_is_not_named_as_the_one_who_scored(store):
    class Broken:
        def score(self, envelope, context):
            raise RuntimeError("no")
    [envelope] = trials(store, load_adapter("reference-orders"), referee=Broken())
    assert envelope.outcome.execution == "PENDING_EVIDENCE" and ran(envelope)["scored_by"]["referee"] is None
    assert ran(envelope)["code"]["parts"]["referee"] is not None               # its code ran all the same


def test_the_digest_of_the_code_is_the_same_for_other_cases_and_settings(store):
    [first] = trials(store, load_adapter("reference-orders"))
    plan = load_pack(ORDERS).plan("dev-2", agent=load_adapter("reference-orders").manifest(), environment=EnvSpec(kind="simulator"),
                                  protocol_version="t")
    batch = schedule(store, [plan], name="other")
    [second] = asyncio.run(run_batch(store, batch.batch_id, TrialWorker(store=store, referee=LegacyOrdersReferee()), load_adapter("reference-orders")))
    assert ran(first)["code"] == ran(second)["code"]
    assert first.outcome.identity.configuration_digest != second.outcome.identity.configuration_digest


# -- the agent's time begins when the agent begins --------------------------------------------------------------------------

def timed(envelope):
    [found] = [item["payload"] for item in envelope.source_facts["orchestrator"] if item["kind"] == "agent_timed"]
    assert [event.payload for event in envelope.events if event.kind == "agent_timed"] == [found]
    return found


def test_what_comes_before_and_after_the_agent_is_not_its_time(store):
    """Each of the three phases fits the limit, all together do not."""
    async def prepares(act, session):
        await asyncio.sleep(0.7)
        session.agent_starts()
        await asyncio.sleep(0.7)
        report = await act(session)
        session.agent_ends()
        await asyncio.sleep(0.7)
        session.agent_starts(), session.agent_ends()                          # only the first call of each counts
        return report
    [envelope] = trials(store, Scripted(prepares), wall_seconds=2)
    assert envelope.outcome.task == "COMPLETED" and envelope.attempt.terminal_reason is None
    seconds = timed(envelope)
    assert seconds["seconds_before_the_agent"] >= 0.65 and seconds["seconds_after_the_agent"] >= 0.65
    assert 0.65 <= envelope.outcome.cost.wall_seconds < 2 and seconds["seconds_of_the_agent"] == round(envelope.outcome.cost.wall_seconds, 3)


def test_an_adapter_that_says_nothing_is_timed_from_the_beginning(store):
    async def slow(act, session):
        await asyncio.sleep(0.3)
        return await act(session)
    [envelope] = trials(store, Scripted(slow))
    assert envelope.outcome.cost.wall_seconds >= 0.3
    assert not any(event.kind == "agent_timed" for event in envelope.events)


def test_the_agents_own_limit_is_still_its_limit(store):
    async def too_slow(act, session):
        await asyncio.sleep(0.2)
        session.agent_starts()
        await asyncio.sleep(60)
    [envelope] = trials(store, Scripted(too_slow), wall_seconds=0.4)
    assert (envelope.outcome.execution, envelope.attempt.terminal_reason) == ("COMPLETED", "WALL_CAP_REACHED")
    assert 0.35 <= envelope.outcome.cost.wall_seconds < 30 and timed(envelope)["seconds_before_the_agent"] >= 0.15


@pytest.mark.parametrize("error", [RuntimeError, TimeoutError])
@pytest.mark.parametrize("cut_off", [True, False], ids=["never ends", "fails"])
def test_a_start_that_never_ends_or_fails_is_no_result_of_the_agent(store, error, cut_off):
    async def starts(act, session):
        try:
            await asyncio.sleep(60 if cut_off else 0)
        except asyncio.CancelledError:
            pass
        raise error("the process did not start")
    first, second = trials(store, Scripted(starts), count=2, wall_seconds=2)
    assert (first.outcome.execution, first.outcome.task) == ("INFRA_ERROR", None)
    assert first.attempt.terminal_reason == f"ADAPTER_ERROR:{error.__name__}" and ran(first)["scored_by"]["referee"] is None
    assert second.outcome.task == "COMPLETED"


def test_work_after_the_agent_that_never_ends_is_not_the_agents_limit(store):
    async def hangs(act, session):
        session.agent_starts()
        session.submit(await act(session))
        session.agent_ends()
        await asyncio.sleep(60)
    [envelope] = trials(store, Scripted(hangs), wall_seconds=2)
    assert (envelope.outcome.execution, envelope.attempt.terminal_reason) == ("INFRA_ERROR", "ADAPTER_ERROR:TimeoutError")


@pytest.mark.parametrize("which", ["agent_starts", "agent_ends"])
@pytest.mark.parametrize("told", [False, True], ids=["nobody was told yet", "being cut off"])
def test_a_call_just_as_the_limit_runs_out_gives_no_new_time(store, which, told):
    """Too late to start: the agent had no time, so nothing is its fault. Too late to end: its time was over."""
    async def late(act, session):
        if told:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                getattr(session, which)()
                raise
        time.sleep(0.3)                                                      # the limit passes while the loop is blocked
        getattr(session, which)()
        await asyncio.sleep(60)
    [envelope] = trials(store, Scripted(late), wall_seconds=0.2)
    expected = ("INFRA_ERROR", "ADAPTER_ERROR:TimeoutError") if which == "agent_starts" else ("COMPLETED", "WALL_CAP_REACHED")
    assert (envelope.outcome.execution, envelope.attempt.terminal_reason) == expected and envelope.outcome.cost.wall_seconds < 30


def test_a_stop_during_the_start_is_a_stop(store):
    async def starting(act, session):
        batch.cancel()
        await asyncio.sleep(60)

    async def main():
        nonlocal batch
        plan = load_pack(ORDERS).plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="t")
        batch = asyncio.create_task(run_batch(store, schedule(store, [plan], name="t").batch_id, TrialWorker(store=store), adapter))
        with pytest.raises(asyncio.CancelledError, match="sealed as STOPPED"):
            await batch
    batch, adapter = None, Scripted(starting)
    asyncio.run(main())
    [envelope] = store.envelopes()
    assert (envelope.outcome.execution, envelope.attempt.terminal_reason) == ("STOPPED", "TASK_CANCELLED")


def test_a_crash_during_the_start_is_the_agents_own(store):
    async def crashes(act, session):
        raise AgentError("ImportError", "no module named x", where="agent.py, line 1")
    [envelope] = trials(store, Scripted(crashes))
    assert envelope.outcome.execution == "COMPLETED"
    assert envelope.attempt.terminal_reason == "AGENT_ERROR:ImportError (agent.py, line 1): no module named x"
