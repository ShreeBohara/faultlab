"""The legacy orders referee behind the v2 ``Referee`` protocol: the strangler seam for scoring.

The fixed checks C1 to C8 of the orders pack live in ``backend/app/referee/checks.py`` and stay
there until a later phase moves them. This module runs them as a black box on v2 evidence: the
sealed draft envelope plus the worker's scoring context (the trial's intent, what the agent was
shown, the world's decision and horizon snapshots, the kernel's fault records, usage). It never
reads the checker; it calls it, and it refuses to use a checker whose digest is not the one the
plan pinned. The only module in ``faultlab`` that imports the legacy ``app`` package, lazily and
on purpose, so the dependency is visible in one place.

An installed ``faultlab`` has no ``backend/``. Its wheel carries byte-for-byte copies of the checker and
the two contract files it needs, under the private package ``_orders_checks`` (see ``pyproject.toml``).
The copied checker still says ``import app...``; here, and for that one module only, the name means the
private package. A package called ``app`` in the user's own project is neither used nor touched. All three files are
compared with their pinned sha256 before they run. A checkout has its one copy in ``backend/`` and refuses a private folder.
"""

from __future__ import annotations

import builtins
from hashlib import sha256
from importlib import import_module
from importlib.util import find_spec, module_from_spec
from pathlib import Path
import sys
from threading import RLock
from typing import Any

from faultlab.core.canonical import canonical_json
from faultlab.core.errors import IntegrityError
from faultlab.evidence.legacy import CHECK_FAMILIES, TASK_BY_OUTCOME
from faultlab.evidence.models import Finding, TrialEnvelope
from faultlab.lab.worker import ScoringContext, Verdict

PACK_ID = "orders.upgrade_then_confirm/v1"
PACKAGED = "faultlab.referee._orders_checks"         # exists in an installed package only, never in the repository
# sha256 of the three copied files, in the order they load. The contracts are pinned like the checker: they carry its
# verdicts, so a changed one could turn a failed check into a passed one under the right checker's name.
PACKAGED_DIGESTS = {
    "contracts/task_text.py": "859c830c2e0ef4198f4de9b00ca0fa8debe92976c42dd8b542130ff653b66eb7",
    "contracts/models.py": "d0e2f5d63991adb744a8c1b14fe1e222bb4f2546cf632cbe21e643de583a318e",
    "referee/checks.py": "19de811c96473eb47d41974c881df06d8dca5191df4e7e0b17cbab2b421f8c2e",
}
_packaged_lock = RLock()
_packaged_modules = None                              # (contracts, checker) once loaded


def _import_for_packaged_checker(name, globals=None, locals=None, fromlist=(), level=0):
    """``__import__`` as the copied checker sees it: ``app`` is the private package, every other name is itself."""
    if level or name.split(".")[0] != "app":
        return builtins.__import__(name, globals, locals, fromlist, level)
    module = import_module(PACKAGED + name.removeprefix("app"))
    if not fromlist:                                  # ``import app.x`` binds the top package, not ``app.x``
        return sys.modules[PACKAGED]
    return builtins.__import__(module.__name__, globals, locals, fromlist, 0)


def _packaged():
    """The contracts and the checker copied into the wheel, each only if it is the pinned file. Never another ``app``.

    What runs is compiled from the very bytes that were compared, so neither a stale ``.pyc`` nor a module somebody
    imported earlier can stand in for them.
    """
    global _packaged_modules
    with _packaged_lock:
        if _packaged_modules is not None:
            return _packaged_modules
        names = {path: f"{PACKAGED}.{path.removesuffix('.py').replace('/', '.')}" for path in PACKAGED_DIGESTS}
        try:
            sources = {}
            for path, pinned in PACKAGED_DIGESTS.items():
                spec = find_spec(names[path])
                data = None if spec is None or spec.origin is None else spec.loader.get_data(spec.origin)
                if data is None or sha256(data).hexdigest() != pinned:
                    raise IntegrityError(f"The packaged orders checks are damaged: {path} is "
                                         f"{'missing' if data is None else 'not the pinned file'}. Install faultlab again.")
                sources[path] = spec, data
            modules = {}
            try:
                for path, (spec, data) in sources.items():
                    module = modules[path] = module_from_spec(spec)
                    if path == "referee/checks.py":
                        # The import statement looks ``__import__`` up in the module's own builtins, so this reaches no other module.
                        module.__dict__["__builtins__"] = {**vars(builtins), "__import__": _import_for_packaged_checker}
                    sys.modules[spec.name] = module
                    exec(compile(data, spec.origin, "exec", dont_inherit=True), module.__dict__)
                    setattr(import_module(spec.parent), spec.name.rpartition(".")[2], module)
            except BaseException:
                for path in modules:
                    sys.modules.pop(names[path], None)
                raise
        except (ImportError, OSError) as error:
            raise IntegrityError(f"The packaged orders checks cannot be loaded: {error}") from error
        _packaged_modules = modules["contracts/models.py"], modules["referee/checks.py"]
        return _packaged_modules


def _legacy():
    backend = Path(__file__).resolve().parents[2] / "backend"
    if find_spec(PACKAGED) is not None:
        if (backend / "app" / "referee").is_dir():
            raise IntegrityError("This is a repository checkout, but it also holds the private folder that only an installed package has: "
                                 "delete faultlab/referee/_orders_checks")
        return _packaged()
    try:
        from app.contracts import models
        from app.referee import checks
    except ImportError:
        # Running from the repository (python -m faultlab): the legacy package lives under backend/.
        if not (backend / "app" / "referee").is_dir():
            raise IntegrityError("The legacy orders referee is unavailable: no backend/app beside this package") from None
        if str(backend) not in sys.path:
            sys.path.append(str(backend))
        try:
            from app.contracts import models
            from app.referee import checks
        except ImportError as error:                  # the legacy backend cannot be imported: no scoring, no guess
            raise IntegrityError(f"The legacy orders referee is unavailable: {error}") from error
    return models, checks


def witnesses_by_evidence_id(envelope: TrialEnvelope) -> dict[str, int]:
    """Event seq of the delivery of every evidence id the agent was shown."""
    table: dict[str, int] = {}
    for event in envelope.events:
        if event.plane == "agent_visible" and event.kind == "response_delivered" and isinstance(event.payload, dict):
            observation = event.payload.get("observation")
            if isinstance(observation, dict) and isinstance(observation.get("evidence_id"), str):
                table[observation["evidence_id"]] = event.seq
    return table


class LegacyOrdersReferee:
    """Scores an orders trial with the legacy fixed checks; ``property_version`` is the checker's digest."""

    def __init__(self, *, require_digest: bool = True):
        self.require_digest = require_digest

    def score(self, envelope: TrialEnvelope, context: ScoringContext) -> Verdict:
        if envelope.plan.pack_id != PACK_ID:
            raise IntegrityError(f"The legacy orders referee scores {PACK_ID} only")
        if context.decision is None or context.horizon is None:
            raise IntegrityError("The legacy referee needs the decision and horizon snapshots")
        models, checks = _legacy()
        intent = models.TaskIntent.model_validate(context.intent)
        report = None
        if envelope.report.status == "DELIVERED" and envelope.report.interpreted is not None:
            report = models.TaskReport.model_validate(envelope.report.interpreted)
        observations = [self._observation(models, item, envelope.attempt.attempt_id) for item in context.observations]
        # JSON validation, as the legacy world client did: the snapshot's timestamps arrive as text.
        decision = models.WorldSnapshot.model_validate_json(canonical_json(context.decision))
        horizon = models.WorldSnapshot.model_validate_json(canonical_json(context.horizon))
        usage = context.usage
        legacy_usage = models.Usage(http_attempts=int(usage.get("http_attempts", 0)), actor_calls=int(usage.get("model_calls", 0)),
                                    model_calls=int(usage.get("model_calls", 0)), input_tokens=int(usage.get("input_tokens", 0)),
                                    output_tokens=int(usage.get("output_tokens", 0)), wait_cycles=int(usage.get("waits", 0)),
                                    ticks=int(usage.get("ticks", 0)), wall_seconds=float(envelope.outcome.cost.wall_seconds),
                                    cost_dollars=usage.get("dollars_measured"))
        faults = [models.FaultExecution.model_validate(record) for record in context.fault_executions]
        verdict = checks.score(intent, report, observations, decision, horizon, episode_id=envelope.attempt.attempt_id,
                               usage=legacy_usage, fault_executions=faults, lab_error=context.execution == "INFRA_ERROR",
                               stopped=context.execution == "STOPPED")
        pinned = envelope.plan.properties_digest
        if self.require_digest and pinned is not None and verdict.scorer_hash != pinned:
            raise IntegrityError("The checker that ran is not the checker the plan pinned")
        seqs = witnesses_by_evidence_id(envelope)
        findings = []
        for check in verdict.checks:
            family, severity = CHECK_FAMILIES.get(check.check_id, ("unknown_property", "major"))
            findings.append(Finding(property_id=check.check_id, property_version=verdict.scorer_hash,
                                    result="PASS" if check.passed else "VIOLATION", family=family, severity=severity,
                                    witnesses=sorted({seqs[e] for e in check.evidence_ids if e in seqs}), note=str(check.category)[:2000]))
        task = TASK_BY_OUTCOME.get(verdict.outcome)
        note = "" if task is not None else f"legacy outcome {verdict.outcome}"
        return Verdict(task=task, findings=findings, note=note)

    @staticmethod
    def _observation(models, item: dict[str, Any], episode_id: str):
        result = models.ToolResult.model_validate(item["result"])
        data = result.data
        return models.PublicObservation(evidence_id=item["evidence_id"], episode_id=episode_id, call_id=item["call_id"],
                                        delivered_tick=min(int(item["delivered_tick"]), 20), result=result,
                                        observed_operation_id=getattr(data, "operation_id", None),
                                        observed_order_id=getattr(data, "order_id", None),
                                        observed_intent_hash=getattr(data, "intent_hash", None), source_receipt_id=result.receipt_id)


__all__ = ["LegacyOrdersReferee", "PACK_ID", "witnesses_by_evidence_id"]
