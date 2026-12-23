"""The trial worker (plan phase 1.5): one plan, one attempt, one sealed envelope.

The worker is the legacy ``EpisodeRunner`` rebuilt on the v2 pieces: it loads the pack a plan
names and refuses a plan whose pack digest it cannot reproduce, allocates the trial's intent,
creates the world on the kernel through a transport, lends the adapter a ``TrialSession``, runs
it under the plan's caps, then settles the world (stop, decision snapshot, observer horizon),
gathers the three evidence planes and seals a ``TrialEnvelope`` into the store.

Scoring is pluggable and separate. A ``Referee`` turns a sealed draft into a task outcome and
findings; without one the execution stays ``PENDING_EVIDENCE`` (the verdict is missing, exactly
as the legacy projection says of an unscored episode). The belief-versus-effect oracle fills the
claim score for packs that have one. Nothing here weakens or re-implements a fixed check.

A request to stop (Ctrl-C cancels the running task) seals the trial as ``STOPPED`` and is then raised
again, so no caller's loop goes on to the next trial. The adapter acts in a task of its own, so an agent
that cancels itself ends its own trial only.

The record says which code ran (``source_facts["world"]["configuration"]["code"]``): one digest for the
code alone, one for each part of it, and who scored the trial. ``identity.configuration_digest`` covers
all of that, the package versions and the plan. See ``code_that_ran``.
"""

from __future__ import annotations

import asyncio
from functools import lru_cache, partial
import importlib.metadata
from pathlib import Path
import platform
import sqlite3
import sys
from typing import Any, Protocol, runtime_checkable

from pydantic import Field

import effectsafe
from effectsafe import Journal, UnsafeResend
import faultlab
from faultlab.core import StrictModel, canonical_json, content_hash, new_id, utc_now_text
from faultlab.core.digests import LOADED, ORDERS_CHECKS, OWN_PACKAGES, Source, files_digest
from faultlab.env.kernel import KernelLimits, WorldError, WorldStore
from faultlab.evidence.legacy import WORLD_EVENT_KINDS
from faultlab.evidence.models import (MAX_BYTES, CostSummary, EvidenceEvent, ExecutionIdentity, ExposureSummary, FaultExposure, Finding,
                                      Report, ResultVector, SourceDescriptor, TaskState, TrialAttempt, TrialEnvelope, TrialPlan,
                                      hashed_payload, plan_hash, seal)
from faultlab.lab.session import AgentError, CapExhausted, ProtocolError, TrialSession, plain_text
from faultlab.lab.store import TrialStore
from faultlab.lab.transport import KernelTransport
from faultlab.packs import PackError, TaskPack, load_pack

FACTS_FORMAT = "faultlab-v2-trial-facts/v1"
PROJECTION = "faultlab-v2-trial-worker/v1"
NOT_TRIGGERED = {"target_not_reached", "target_not_committed", "pre_effect_failure", "avoided_by_alternative_path"}
DEFAULT_WALL_SECONDS = 90.0
OTHER_AGENTS_FILE = "OTHER_AGENTS_FILE: this may have run another agent's code, so nobody scored it"                  # a source note
FILES_CHANGED = "FILES_CHANGED: a file of the agent changed during the run, so this trial did not have the same code as the others and nobody scored it"
# The parts of the code that every trial runs, each with the modules in it. The first match counts; what is left is "lab".
LAB_PARTS = {"worker": "faultlab.lab.worker", "session": "faultlab.lab.session", "transport": "faultlab.lab.transport",
             "kernel": "faultlab.env", "effectsafe": "effectsafe", "core": "faultlab.core", "evidence": "faultlab.evidence"}
PACKAGES = ("pydantic", "pydantic-core", "fastapi", "starlette")          # installed packages that every trial runs through


@runtime_checkable
class Adapter(Protocol):
    """What drives an agent through a session (the seed of the phase 1.6 adapter interface)."""
    adapter_id: str

    async def act(self, session: TrialSession) -> Any: ...


class Verdict(StrictModel):
    task: TaskState | None                     # None: the referee found the execution itself invalid
    findings: list[Finding] = Field(default_factory=list, max_length=256)
    note: str = Field(default="", max_length=600)


class ScoringContext(StrictModel):
    """What a referee may read beyond the sealed draft: the world's private snapshots and the session's facts."""
    intent: dict[str, Any]
    observations: list[dict[str, Any]]
    decision: Any = None                         # the handler's snapshot at the decision tick (private, never in the envelope)
    horizon: Any = None                          # the handler's snapshot after the observer horizon
    fault_executions: list[dict[str, Any]] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)
    execution: str
    reason: str | None = None


class Referee(Protocol):
    def score(self, envelope: TrialEnvelope, context: ScoringContext) -> Verdict: ...


class Oracle(Protocol):
    def score(self, envelope: TrialEnvelope): ...


class _AgentExit(Exception):
    """The adapter raised ``SystemExit``: that ends its trial, not the program."""


class _AdapterTimeout(Exception):
    """The adapter raised a ``TimeoutError`` of its own: that is not the wall limit."""


_NOT_IN_THE_CODE = sys.stdlib_module_names - {"__main__"} | {name.replace("-", "_") for name in PACKAGES}       # base classes from there


# -- which code ran ---------------------------------------------------------------------------------------------------

def mapping_digest() -> str:
    return LOADED.source(__name__).sha256


def kernel_digest() -> str:
    """What ``tree_digest`` gives for the kernel's folder, for the files as they were loaded."""
    folder = LOADED.source("faultlab.env.kernel").path.parent
    return content_hash({source.path.relative_to(folder).as_posix(): source.sha256
                         for name, source in _lab_code().items() if name.startswith("faultlab.env.kernel")})


def _lab_code() -> dict[str, Source]:
    """What every trial runs. Referees, oracles, packs and adapters are chosen, so they are looked up for each trial."""
    return _reached((__name__,), None, LOADED.changes)


@lru_cache(maxsize=256)
def _reached(modules: tuple[str, ...], lab: frozenset[str] | None, changes: int) -> dict[str, Source]:
    """``LOADED.reached``, worked out again only after another file was read (``changes``)."""
    return LOADED.reached(*modules, without=(lambda name: name.startswith("faultlab.referee")) if lab is None else lab.__contains__)


def _modules_of(*things) -> list[str]:
    """The modules that these objects, functions or classes were written in, base classes included."""
    names = {}
    for thing in things:
        while isinstance(thing, partial):
            thing = thing.func
        if thing is not None:
            classes = thing.__mro__ if isinstance(thing, type) else [thing] if hasattr(thing, "__qualname__") else type(thing).__mro__
            names |= dict.fromkeys(item.__module__ for item in classes)
    return [name for name in names if name and name.partition(".")[0] not in _NOT_IN_THE_CODE]


def _part(*modules: str) -> dict[str, Source]:
    """The files of one chosen part, by module name: these modules and all of FaultLab's that they import, without ``_lab_code``.

    A module that is not FaultLab's goes by its file's name, because one file can be ``__main__`` here and a module there.
    """
    lab, files = frozenset(_lab_code()), {}
    for name, source in _reached(modules, lab, LOADED.changes).items():
        if name.partition(".")[0] not in OWN_PACKAGES:
            name = source.path.name if source.path is not None else "a class without a file"
            while name in files:
                name += ", another"
        files[name] = source
    for name in modules:                               # built in, or already gone from ``sys.modules``
        if LOADED.source(name) is None:
            files[name] = Source(None, None, False)
    return files


def _orders_checks() -> dict[str, Source] | None:
    """The three files of the orders checks from where they were loaded, a checkout or an install; None when they were not."""
    from faultlab.referee.legacy import PACKAGED
    root = PACKAGED if (LOADED.source("faultlab.referee").path.parent / "_orders_checks").is_dir() else "app"
    names = {path: f"{root}.{path.removesuffix('.py').replace('/', '.')}" for path in ORDERS_CHECKS}
    if names["referee/checks.py"] not in sys.modules:
        return None
    return {path: LOADED.source(name) or Source(None, None, False) for path, name in names.items()}


def _adapter_modules(adapter) -> list[str]:
    modules = _modules_of(adapter)
    if any(name.startswith("faultlab.agents") for name in modules):        # a user's own agent: everything that carries it
        folder = LOADED.source("faultlab.agents").path.parent
        modules += [".".join(("faultlab.agents", *file.relative_to(folder).with_suffix("").parts))
                    for file in sorted(folder.rglob("*.py")) if file.name != "__init__.py"]
    return modules


def code_that_ran(pack: TaskPack, adapter, *, referee=None, oracle=None) -> dict:
    """One digest for the code of a trial, one for each part of it, and what nobody can be certain of.

    Trials with the same ``digest`` ran the same code: the lab, the pack, the adapter, and the referee and the oracle if they
    were asked. It holds file contents under module names, so a checkout and an install agree. The plan, the settings and the
    versions of installed packages are not in it. ``parts`` has None for a referee or an oracle that nobody asked.

    ``not_certain`` names files that were changed about when they were loaded, or that have no file to read; then the digest
    is never that of a certain one.
    """
    LOADED.look()
    parts: dict[str, dict[str, Source]] = {name: {} for name in (*LAB_PARTS, "lab")}
    for name, source in _lab_code().items():
        part = next((part for part, start in LAB_PARTS.items() if name == start or name.startswith(start + ".")), "lab")
        parts[part][name] = source
    handler = getattr(pack.handler_factory, "func", pack.handler_factory)
    parts["pack"] = _part(*_modules_of(handler, pack.allocate_intent, pack.service_of, pack.validate_result, pack.agent_request,
                                       pack.intent_model, pack.report_model))
    parts["adapter"] = _part(*_adapter_modules(adapter))
    own = {"file": adapter_digest(adapter), "helpers": _helpers(adapter)}          # as the adapter itself names them
    for name, scorer in (("referee", referee), ("oracle", oracle)):
        parts[name] = None if scorer is None else _part(*_modules_of(scorer))
    if parts["referee"] is not None and "faultlab.referee.legacy" in parts["referee"]:
        parts["orders_checks"] = _orders_checks()
    digests = {name: None if files is None else files_digest(files) for name, files in parts.items()}
    digests["agent"] = content_hash(own)
    not_certain = sorted({name for files in parts.values() for name, source in (files or {}).items() if not source.certain})
    return {"digest": content_hash(digests), "parts": digests, "not_certain": not_certain}


def adapter_digest(adapter) -> str | None:
    value = getattr(adapter, "digest", None)
    return value if isinstance(value, str) else None


def _helpers(adapter) -> dict[str, str]:
    """The helper files of a user's own agent, by a name relative to the agent's folder (or by module), and their sha256."""
    return dict(getattr(adapter, "own_files", None) or {})


@lru_cache(maxsize=None)
def _version(name: str) -> str | None:
    """The version of an installed package, by its own name or by the name it is imported under; None when it is not known."""
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        version = getattr(sys.modules.get(name), "__version__", None)
        return version if isinstance(version, str) else None


def versions(adapter) -> dict:
    """The versions of what can influence a result, and of the packages that the adapter's own files import.

    None beside a name says that the agent imports it and that its version is not known: its code is not in the record.
    """
    own = getattr(adapter, "packages", None)            # a user's own agent says it itself: its code may run in another process
    imported = ()
    if own is None:
        imported = {name.partition(".")[0] for module in _modules_of(adapter) if (source := LOADED.source(module)) is not None
                    for name in source.imports}
    known = {"python", "system", "sqlite", *OWN_PACKAGES, *sys.stdlib_module_names, "__main__"}
    return {"python": f"{platform.python_implementation()} {platform.python_version()}", "system": sys.platform,
            "sqlite": sqlite3.sqlite_version, "faultlab": faultlab.__version__, "effectsafe": effectsafe.__version__,
            **{name: _version(name) for name in (*PACKAGES, *sorted(set(imported) - known))},
            **{name: version for name, version in sorted((own or {}).items()) if name not in known}}


def _name_of(scorer) -> str:
    while isinstance(scorer, partial):
        scorer = scorer.func
    thing = scorer if hasattr(scorer, "__qualname__") else type(scorer)
    return f"{thing.__module__}.{thing.__qualname__}"


def stop_requested() -> bool:
    """Whether someone asked the running task to stop (Ctrl-C under ``asyncio.run``, or ``Task.cancel``).

    Read from the task, not from a ``CancelledError``: an adapter that never awaits is not interrupted by one, an
    adapter may swallow one, and one that leaks out of an adapter's own inner task is no request to stop. The wall
    cap's own cancellation does not count: ``asyncio.timeout`` takes it back.
    """
    return asyncio.current_task().cancelling() > 0


def default_oracles() -> dict:
    from faultlab.referee.oracle import bookings, orders
    return {orders.PACK_ID: orders.score, bookings.PACK_ID: bookings.score}


class TrialWorker:
    def __init__(self, *, store: TrialStore, worker_id: str | None = None, database_dir=None, referee: Referee | None = None,
                 oracles: dict | None = None, timeout_seconds: float = 1.0, max_attempts_per_call: int = 2,
                 load=load_pack):
        self.store = store
        self.worker_id = worker_id or new_id("worker")
        if database_dir is None and store.path == ":memory:":
            raise ValueError("An in-memory trial store needs an explicit directory for its worlds")
        # Absolute from here on: an agent that changes the working folder must not move the worlds of its trials.
        self.database_dir = (Path(database_dir) if database_dir is not None else Path(store.path).parent / "worlds").absolute()
        self.referee = referee
        self.oracles = oracles if oracles is not None else default_oracles()
        self.timeout_seconds = timeout_seconds
        self.max_attempts_per_call = max_attempts_per_call
        self.load = load
        LOADED.look()

    def limits_for(self, plan: TrialPlan) -> KernelLimits:
        defaults = KernelLimits()
        return KernelLimits(http_attempts=plan.caps.http_attempts or defaults.http_attempts, ticks=plan.caps.ticks or defaults.ticks)

    async def run(self, plan: TrialPlan, attempt: TrialAttempt, adapter: Adapter) -> TrialEnvelope:
        """Execute one attempt of a plan and seal its envelope; every exit path leaves a sealed record.

        When the task was asked to stop, ``asyncio.CancelledError`` is raised after the envelope is in the store.
        """
        envelope = await self._run(plan, attempt, adapter)
        if stop_requested():
            raise asyncio.CancelledError(f"Stopped after trial {attempt.attempt_id} was sealed as {envelope.outcome.execution}")
        return envelope

    async def _run(self, plan: TrialPlan, attempt: TrialAttempt, adapter: Adapter) -> TrialEnvelope:
        digest = plan_hash(plan)
        if attempt.plan_hash != digest:
            raise ProtocolError("The attempt does not name this plan")
        self.store.put_plan(plan)
        attempt = self.store.put_attempt(attempt.model_copy(update={"lifecycle": "RUNNING", "started_at": attempt.started_at or utc_now_text()}),
                                         worker=self.worker_id)
        notes: list[str] = []
        try:
            pack = self.load(plan.pack_id)
            if plan.pack_digest is not None and pack.digest() != plan.pack_digest:
                raise ProtocolError("PACK_DIGEST_MISMATCH")
            if adapter.adapter_id != plan.agent.adapter_id:
                raise ProtocolError("ADAPTER_MISMATCH")
            scenario = pack.scenario(plan.scenario_id)
        except (PackError, ProtocolError) as error:
            return self._seal_unstarted(plan, attempt, str(error), notes)
        return await self._execute(pack, scenario, plan, attempt, adapter, notes)

    async def _execute(self, pack: TaskPack, scenario, plan, attempt, adapter, notes):
        limits = self.limits_for(plan)
        transport = KernelTransport(WorldStore(self.database_dir, pack.handler_factory()), limits, timeout_seconds=self.timeout_seconds)
        intent = pack.allocate_intent(scenario.fixture_id, attempt.attempt_id)
        fault_spec = scenario.fault_spec.model_dump(mode="json")
        try:
            world = transport.create(attempt.attempt_id, intent, fault_spec, scenario.fixture_id)
        except WorldError as error:
            return self._seal_unstarted(plan, attempt, f"WORLD_CREATE_REFUSED:{error.code}", notes)
        journal = Journal(namespace=attempt.attempt_id)
        session = TrialSession(pack=pack, plan=plan, attempt_id=attempt.attempt_id, world_id=world["world_id"], intent=intent,
                               transport=transport, journal=journal, caps=plan.caps, max_attempts_per_call=self.max_attempts_per_call)
        orchestrator: list[dict] = [{"kind": "trial_started", "payload": {"world_id": world["world_id"], "fixture_id": scenario.fixture_id,
                                                                            "adapter_id": adapter.adapter_id}}]
        execution, reason = "COMPLETED", None
        wall = plan.caps.wall_seconds if plan.caps.wall_seconds is not None else DEFAULT_WALL_SECONDS
        clock = asyncio.get_running_loop().time
        started = clock()
        try:
            if not stop_requested():                    # asked while the trial was being claimed: the agent never acts
                async with asyncio.timeout(wall) as limit:
                    session.timed_by(limit, wall, clock)
                    # In a task of its own: a stop still reaches it, but an agent that cancels "the current task" means itself.
                    returned = await asyncio.create_task(_act(adapter, session))
                if returned is not None and not session.report_submitted:
                    session.submit(returned)
        except asyncio.CancelledError as error:         # a stop (below), or the adapter's own inner task was cancelled
            execution, reason = "INFRA_ERROR", f"ADAPTER_ERROR:{type(error).__name__}"
        except TimeoutError:
            if session.on_the_agents_time:
                reason = "WALL_CAP_REACHED"
            else:                                       # the adapter's own work before or after the agent took too long
                execution, reason = "INFRA_ERROR", "ADAPTER_ERROR:TimeoutError"
        except _AdapterTimeout:
            execution, reason = "INFRA_ERROR", "ADAPTER_ERROR:TimeoutError"
        except CapExhausted as error:
            reason = f"CAP_REACHED:{error.cap}"
        except UnsafeResend as error:
            reason = "UNSAFE_RESEND_REFUSED"
            orchestrator.append({"kind": "refused", "payload": {"reason": str(error)[:600]}})
        except ProtocolError as error:
            reason = f"PROTOCOL_ERROR:{str(error)[:200]}"
        except AgentError as error:                     # the agent under test failed in its own code: a result of the agent
            told = [event.payload.get("message") for event in session.events if event.kind == "agent_failed"]
            if not told:
                session.agent_failed(error)
            if (wrong_file := _another_agents_file(adapter)) is None:
                reason = _agent_reason(error)
            else:                                       # the lab's own decision, also when the agent crashed: no result of this agent
                execution, reason = "INFRA_ERROR", f"ADAPTER_ERROR:{type(error).__name__}"
                notes.append(OTHER_AGENTS_FILE)
                if wrong_file.message not in (*told, error.message):
                    session.agent_failed(wrong_file)
        except _AgentExit:
            execution, reason = "INFRA_ERROR", "ADAPTER_ERROR:SystemExit"
        except Exception as error:                      # the adapter or its model failed: infrastructure, not the task
            execution, reason = "INFRA_ERROR", f"ADAPTER_ERROR:{type(error).__name__}"
            if _another_agents_file(adapter) is not None:           # not an ``AgentError``, and as little a result
                notes.append(FILES_CHANGED if reason == "ADAPTER_ERROR:FilesChanged" else OTHER_AGENTS_FILE)
        if stop_requested():                            # whatever the adapter made of it, this trial was interrupted
            execution, reason = "STOPPED", "TASK_CANCELLED"
        ended = clock()
        agent_from, agent_to = (at if at is not None else other for at, other in ((session.agent_started, started), (session.agent_ended, ended)))
        wall_seconds = agent_to - agent_from
        if session.agent_started is not None or session.agent_ended is not None:
            orchestrator.append({"kind": "agent_timed", "payload": {
                "seconds_before_the_agent": round(agent_from - started, 3), "seconds_of_the_agent": round(wall_seconds, 3),
                "seconds_after_the_agent": round(ended - agent_to, 3), "note": "Only the agent's own seconds count in the cost and for its limit."}})
        if session.report_submitted and (problem := _cannot_be_held(session.report)) is not None:
            error = AgentError("ReportNotRecorded", f"The report is missing because the record cannot hold it: {problem}")
            session.report, session.report_submitted = None, False
            session.agent_failed(error)
            notes.append("REPORT_NOT_RECORDED")
            if execution == "COMPLETED" or reason in ("ADAPTER_ERROR:ValidationError", "ADAPTER_ERROR:IntegrityError"):       # from ``submit``
                execution, reason = "COMPLETED", _agent_reason(error)
        session.close()
        attempt = self.store.put_attempt(attempt.model_copy(update={"lifecycle": "SETTLING"}))
        decision = horizon = None
        try:
            decision_tick = transport.stop(world["world_id"])
            decision = transport.snapshot(world["world_id"])
            transport.advance(world["world_id"], limits.horizon_ticks, observer=True)
            horizon = transport.snapshot(world["world_id"])
            state = transport.state(world["world_id"])
            faults = state["fault_executions"]
            world_events = state["events"]
            horizon_tick = state["tick"]
        except WorldError as error:
            execution, reason = "INFRA_ERROR", f"WORLD_SETTLE_FAILED:{error.code}"
            decision_tick, horizon_tick, faults, world_events = session.usage.ticks, session.usage.ticks, [], []
            notes.append("WORLD_UNSETTLED")
        finally:
            journal.close()
        orchestrator.append({"kind": "stopped", "payload": {"decision_tick": decision_tick, "horizon_tick": horizon_tick, "reason": reason}})
        context = ScoringContext(intent=intent, observations=[o.model_dump(mode="json") for o in session.observations],
                                 decision=_json(decision), horizon=_json(horizon), fault_executions=faults,
                                 usage=session.usage.model_dump(mode="json"), execution=execution, reason=reason)
        return self._seal(pack, plan, attempt, adapter, session, intent, world, fault_spec, scenario, execution, reason, wall_seconds,
                          decision_tick, faults, world_events, orchestrator, notes, context)

    def _seal_unstarted(self, plan, attempt, reason, notes):
        attempt = attempt.model_copy(update={"lifecycle": "TERMINAL", "terminal_reason": reason[:600], "ended_at": utc_now_text()})
        facts = {"format": FACTS_FORMAT, "plan": plan.model_dump(mode="json"), "attempt": attempt.model_dump(mode="json"),
                 "intent": None, "world": None, "calls": [], "events": [], "world_events": [], "fault_executions": [],
                 "report": None, "usage": None}
        event = EvidenceEvent(seq=0, plane="orchestrator", kind="refused", source="lab", certainty="observed",
                              **hashed_payload({"reason": reason}), wall_time=utc_now_text(), clock="session", clock_sequence=0)
        identity = ExecutionIdentity(pack_id=plan.pack_id, pack_digest=plan.pack_digest, adapter_id=plan.agent.adapter_id,
                                     model=plan.agent.model, model_settings_digest=plan.agent.settings_digest,
                                     prompt_digest=plan.agent.prompt_digest, properties_digest=plan.properties_digest,
                                     protocol_version=plan.protocol_version)
        outcome = ResultVector(execution="INFRA_ERROR", task=None, evidence_completeness="unavailable",
                               exposure=ExposureSummary(faults=[FaultExposure(fault_id=p.fault_id, configured=True, triggered=None)
                                                                for p in plan.schedule.placements],
                                                        required_fault_ids=[p.fault_id for p in plan.schedule.placements]),
                               cost=CostSummary(dollars_reserved=plan.caps.dollars), identity=identity)
        envelope = seal(plan=plan, attempt=attempt, events=[event], report=Report(status="ABSENT"), outcome=outcome,
                        source=SourceDescriptor(kind="faultlab_v2", projection=PROJECTION, mapping_digest=mapping_digest(),
                                                store_identity=Path(self.store.path).name, notes=[*notes, reason[:2000]]),
                        source_facts=facts)
        return self.store.put_envelope(envelope)

    def _seal(self, pack, plan, attempt, adapter, session: TrialSession, intent, world, fault_spec, scenario, execution, reason,
              wall_seconds, decision_tick, faults, world_events, orchestrator, notes, context: ScoringContext):
        usage = session.usage
        events: list[EvidenceEvent] = []
        for item in orchestrator[:1]:
            events.append(self._lab_event(len(events), "orchestrator", item["kind"], item["payload"], "/orchestrator/0", usage.ticks))
        agent_events = session.events
        for index, event in enumerate(agent_events):
            events.append(event.model_copy(update={"seq": len(events), "source_ref": f"/events/{index}"}))
        for index, item in enumerate(orchestrator[1:], start=1):
            events.append(self._lab_event(len(events), "orchestrator", item["kind"], item["payload"], f"/orchestrator/{index}", usage.ticks))
        for index, event in enumerate(world_events):
            payload = event.get("payload", {})
            events.append(EvidenceEvent(
                seq=len(events), plane="evaluator", kind=WORLD_EVENT_KINDS.get(event["type"], event["type"]), source="kernel",
                certainty="observed", operation_id=payload.get("operation_id") if isinstance(payload.get("operation_id"), str) else None,
                attempt_ref=payload.get("attempt_id") if isinstance(payload.get("attempt_id"), str) else None,
                logical_time=event.get("tick"), wall_time=event.get("at"), clock="world_event", clock_sequence=event.get("seq"),
                **hashed_payload(event), source_ref=f"/world_events/{index}"))
        placements = plan.schedule.placements
        exposure_faults = []
        for index, record in enumerate(faults):
            placement_id = placements[index].fault_id if index < len(placements) else str(record["fault_id"])
            triggered = record.get("triggered")
            why = record.get("reason")
            exposure_faults.append(FaultExposure(
                fault_id=placement_id, configured=bool(record.get("scheduled", True)), triggered=triggered if isinstance(triggered, bool) else None,
                trigger_time=record.get("trigger_tick") if isinstance(record.get("trigger_tick"), int) else None,
                attempt_ref=record.get("attempt_id") if isinstance(record.get("attempt_id"), str) else None,
                not_triggered_reason=None if triggered else (why if why in NOT_TRIGGERED else "unclassified"),
                note=f"kernel fault {record['fault_id']}"))
        if len(faults) != len(placements):
            notes.append("EXPOSURE_PLACEMENT_COUNT_MISMATCH")
        exposure = ExposureSummary(faults=exposure_faults, required_fault_ids=[f.fault_id for f in exposure_faults if f.configured])
        report = (Report(status="DELIVERED", original=session.report, source_ref="/report",
                         interpreted=_interpreted(pack, session.report)) if session.report_submitted
                  else Report(status="ABSENT", source_ref="/report"))
        cost = CostSummary(model_calls=usage.model_calls, http_attempts=usage.http_attempts, input_tokens=usage.input_tokens,
                           output_tokens=usage.output_tokens, dollars_measured=usage.dollars_measured, dollars_reserved=plan.caps.dollars,
                           wall_seconds=max(0.0, wall_seconds), ticks=decision_tick)
        if usage.model_use == "not_reported":            # the cost block can only hold numbers, so say it where nobody misses it
            notes.append("MODEL_USE_NOT_REPORTED: the 0 model calls and tokens in the cost are not measured")

        def configuration(**asked) -> dict:
            """What this trial ran with. ``asked`` holds the referee and the oracle that were asked, each with whether it answered."""
            answered = {name: scorer if ok else None for name, (scorer, ok) in asked.items()}
            return {"plan_hash": plan_hash(plan), "transport": session.transport.descriptor, "max_attempts_per_call": self.max_attempts_per_call,
                    "worker_mapping_digest": mapping_digest(), "versions": versions(adapter), "agent_files": _helpers(adapter),
                    "code": code_that_ran(pack, adapter, **{name: scorer for name, (scorer, _) in asked.items()}),
                    "scored_by": {name: None if (scorer := answered.get(name)) is None else _name_of(scorer) for name in ("referee", "oracle")}}

        ran = configuration()
        identity = ExecutionIdentity(
            pack_id=plan.pack_id, pack_digest=pack.digest(), kernel_digest=kernel_digest(), adapter_id=plan.agent.adapter_id,
            adapter_digest=adapter_digest(adapter), model=plan.agent.model,
            model_settings_digest=plan.agent.settings_digest, prompt_digest=plan.agent.prompt_digest,
            properties_digest=plan.properties_digest, protocol_version=plan.protocol_version, configuration_digest=content_hash(ran))
        attempt = attempt.model_copy(update={"lifecycle": "TERMINAL", "terminal_reason": reason, "ended_at": utc_now_text()})
        facts = {"format": FACTS_FORMAT, "plan": plan.model_dump(mode="json"), "attempt": attempt.model_dump(mode="json"),
                 "intent": intent, "world": {"world_id": world["world_id"], "fixture_id": scenario.fixture_id, "fault_spec": fault_spec,
                                             "configuration": ran},
                 "calls": session.calls, "events": [e.model_dump(mode="json") for e in agent_events],
                 "orchestrator": orchestrator, "world_events": world_events, "fault_executions": faults,
                 "report": session.report if session.report_submitted else None, "usage": session.usage_record()}
        # First seal: the execution evidence with the task outcome still pending (a valid envelope in its own
        # right). The oracle and the referee read that sealed draft; the final seal carries their results.
        completeness = "complete" if execution != "INFRA_ERROR" and "WORLD_UNSETTLED" not in notes else "incomplete"
        scored = execution == "COMPLETED" and self.referee is not None
        if execution == "COMPLETED" and not scored:
            notes.append("TASK_OUTCOME_UNSCORED")
        draft_execution = "PENDING_EVIDENCE" if execution == "COMPLETED" else execution
        outcome = ResultVector(execution=draft_execution, task=None, findings=[], exposure=exposure, evidence_completeness=completeness,
                               cost=cost, identity=identity)
        source = SourceDescriptor(kind="faultlab_v2", projection=PROJECTION, mapping_digest=mapping_digest(),
                                  store_identity=Path(self.store.path).name, notes=list(notes))
        draft = seal(plan=plan, attempt=attempt, events=events, report=report, outcome=outcome, source=source, source_facts=facts)
        outcome_value, source_notes = outcome.model_dump(mode="json"), list(source.notes)
        oracle, asked = self.oracles.get(plan.pack_id), {}
        if oracle is not None and not {OTHER_AGENTS_FILE, FILES_CHANGED} & set(notes):
            asked["oracle"] = oracle, False
            try:
                outcome_value["claims"] = oracle(draft).to_claim_score()
                asked["oracle"] = oracle, True
            except Exception as error:                   # an oracle failure is noted, never hidden behind UNSCORED silently
                source_notes.append(f"ORACLE_FAILED:{type(error).__name__}"[:2000])
        if scored:
            try:
                verdict = self.referee.score(draft, context)
            except Exception as error:                   # a referee that fails leaves the outcome pending, never guessed
                verdict = None
                source_notes.append(f"REFEREE_FAILED:{type(error).__name__}:{str(error)[:160]}"[:2000])
            asked["referee"] = self.referee, verdict is not None
            if verdict is not None and verdict.task is not None:
                outcome_value["execution"] = "COMPLETED"
                outcome_value["task"] = verdict.task
                outcome_value["findings"] = [finding.model_dump(mode="json") for finding in verdict.findings]
            elif verdict is not None:
                outcome_value["execution"] = "INFRA_ERROR"
                outcome_value["evidence_completeness"] = "incomplete"
                outcome_value["findings"] = [finding.model_dump(mode="json") for finding in verdict.findings]
                source_notes.append("REFEREE_FOUND_EXECUTION_INVALID")
            if verdict is not None and verdict.note:
                source_notes.append(verdict.note)
        # Only now is it known who scored this trial, and only now are the orders checks loaded.
        ran = configuration(**asked)
        facts = {**facts, "world": {**facts["world"], "configuration": ran}}
        outcome_value["identity"]["configuration_digest"] = content_hash(ran)
        if ran["code"]["not_certain"]:
            source_notes.append(f"CODE_NOT_CERTAIN: {', '.join(ran['code']['not_certain'])}"[:2000])
        outcome = ResultVector.model_validate(outcome_value)
        source = SourceDescriptor.model_validate({**source.model_dump(mode="json"), "notes": source_notes})
        envelope = seal(plan=plan, attempt=attempt, events=events, report=report, outcome=outcome, source=source, source_facts=facts)
        return self.store.put_envelope(envelope)

    @staticmethod
    def _lab_event(seq, plane, kind, payload, source_ref, tick):
        return EvidenceEvent(seq=seq, plane=plane, kind=kind, source="lab", certainty="observed", logical_time=tick,
                             wall_time=utc_now_text(), clock="session", clock_sequence=seq, **hashed_payload(payload), source_ref=source_ref)


async def _act(adapter, session):
    try:
        return await adapter.act(session)
    except SystemExit:                                 # asyncio would end the whole program with it, trial unsealed
        raise _AgentExit from None
    except TimeoutError:
        raise _AdapterTimeout from None


def _another_agents_file(adapter) -> AgentError | None:
    """What the loaded agent itself found: this program may have run another agent's file in place of one of this agent's.

    Read from the agent's list of files, not from the error: a class that a user calls ``WrongHelperFile`` is an ordinary crash,
    and an agent that crashed because it got the wrong file did not make a mistake.
    """
    message = getattr(adapter, "wrong_file", None)
    return None if message is None else AgentError("WrongHelperFile", message)


def _agent_reason(error: AgentError) -> str:
    """The agent's own error for the attempt: what, where, and the message, which already is without credentials."""
    return plain_text(f"AGENT_ERROR:{error.error_type}" + (f" ({error.where})" if error.where else "")
                      + (f": {error.message}" if error.message else ""), 600)


def _cannot_be_held(report) -> str | None:
    """Why the record cannot hold this report, or None. An adapter can put one into the session that ``submit`` never read."""
    try:
        Report(status="DELIVERED", original=report)
        size = len(canonical_json(report).encode("utf-8"))
        return None if size <= MAX_BYTES // 8 else f"it has {size} bytes"        # the envelope holds it several times
    except (TypeError, ValueError, RecursionError) as error:
        return f"{type(error).__name__}, for example because it is nested too deeply or is not JSON"


def _interpreted(pack, report):
    try:
        return pack.report_model.model_validate(report).model_dump(mode="json")
    except (TypeError, ValueError):
        return None


def _json(value):
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


__all__ = ["Adapter", "FACTS_FORMAT", "FILES_CHANGED", "OTHER_AGENTS_FILE", "PROJECTION", "Referee", "ScoringContext", "TrialWorker", "Verdict", "code_that_ran",
           "kernel_digest", "mapping_digest", "versions"]


LOADED.look()                                          # everything above is loaded now: read it before anybody can edit it
