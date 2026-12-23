"""``faultlab run``: schedule a batch of a pack's scenarios for one adapter and run it to sealed envelopes.

Offline only: the adapters in the registry today need no provider. Every trial is a plan the
scheduler admits under the batch caps, a world on the kernel in this process, and an envelope in
the trial store. The referee is chosen explicitly (``--referee legacy`` runs the orders pack's
fixed checks through the bridge; ``none`` leaves the task outcome pending).

Exit codes: 0 when every planned trial ran and was sealed, whatever its outcome (read ``trials``); 2 when the request
was refused before anything ran; 3 when a planned trial did not run (``stopped`` and ``not_run`` in the output say why
and which); 130 after Ctrl-C, which seals the current trial as STOPPED and starts no other.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import asyncio
import json
import sys

from faultlab.adapters import AdapterError, load_adapter
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, RepetitionPolicy
from faultlab.lab.scheduler import AdmissionRefused, batch_dollars, not_run, run_batch, schedule
from faultlab.lab.store import TrialStore
from faultlab.lab.worker import TrialWorker
from faultlab.packs import PackError, load_pack

PROTOCOL_VERSION = "faultlab/v2"
INTERRUPTED = "INTERRUPTED"
EXIT_REFUSED = 2                      # also argparse's own code for bad arguments
EXIT_INCOMPLETE = 3
EXIT_INTERRUPTED = 130                # the shell's code for a command ended by SIGINT


def build_referee(name: str, pack_id: str):
    if name == "none":
        return None
    if name == "legacy":
        from faultlab.referee.legacy import PACK_ID, LegacyOrdersReferee
        if pack_id != PACK_ID:
            raise ValueError(f"The legacy referee scores {PACK_ID} only")
        return LegacyOrdersReferee()
    if name == "bookings":
        from faultlab.referee.bookings import PACK_ID as BOOKINGS, BookingsReferee
        if pack_id != BOOKINGS:
            raise ValueError(f"The bookings referee scores {BOOKINGS} only")
        return BookingsReferee()
    raise ValueError(f"Unknown referee {name!r}")


def _backend_on_path() -> None:
    """The owner's settings and providers live in the legacy backend package beside this one."""
    import sys
    backend = Path(__file__).resolve().parents[2] / "backend"
    if str(backend) not in sys.path and (backend / "app").is_dir():
        sys.path.append(str(backend))


def load_rule_policy(path):
    """A recovery-rule policy from a JSON file (``faultlab.lab.rules``), or None without one."""
    if path is None:
        return None
    from faultlab.lab.rules import policy_from_json
    return policy_from_json(Path(path).read_text(encoding="utf-8"))


def build_adapter(args, *, trials: int):
    """The registered adapter; the model Actor needs a model, explicit live authorization and the owner's settings.

    A live agent is priced here, before the run creates its store: the batch's largest possible cost, ``trials``
    times the trial bound or a smaller ``--batch-dollars``, must fit under the monthly cap (``app.providers.admission``).
    """
    policy = load_rule_policy(getattr(args, "rule_policy", None))
    presentation = getattr(args, "advice_presentation", None) or "expectation"
    if args.adapter not in ("model-actor", "claude-agent", "pack-actor"):
        if args.model or args.execute_live or policy is not None or presentation != "expectation":
            raise ValueError("--model, --execute-live, --rule-policy and --advice-presentation apply to the model-actor and claude-agent adapters only")
        return load_adapter(args.adapter)
    if not args.model:
        raise ValueError(f"{args.adapter} needs --model (provider:model for model-actor; an API model id for claude-agent)")
    if not args.execute_live:
        raise ValueError(f"{args.adapter} makes live model calls; pass --execute-live to authorize them (declaration and ledger entry first)")
    if not 0 < args.dollars < float("inf"):
        raise ValueError("a live run needs a positive --dollars bound per trial and batch")
    _backend_on_path()
    from app.config import Settings
    from app.providers.admission import check_paid_run, subscription_price
    settings = Settings.from_env()
    if args.adapter == "claude-agent":
        # The Claude Code CLI on the owner's subscription: no API key is used; the bound is the API-equivalent price.
        return load_adapter("claude-agent", model=args.model, cli_path=settings.faultlab_claude_code_bin.strip() or None, rule_policy=policy,
                            advice_presentation=presentation, rates=subscription_price(settings, args.model).rates)
    planned = trials * args.dollars
    check_paid_run(settings, "actor", model=args.model,
                   planned_usd=planned if args.batch_dollars is None else min(args.batch_dollars, planned))
    from app.providers.runtime import RuntimeProvider
    provider = RuntimeProvider(settings, live_authorized=True)
    if args.adapter == "pack-actor":
        if policy is not None or presentation != "expectation":
            raise ValueError("pack-actor runs no recovery rules yet")
        return load_adapter("pack-actor", provider=provider, model=args.model, pack_id=args.pack)
    return load_adapter("model-actor", provider=provider, model=args.model, rule_policy=policy, advice_presentation=presentation)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="faultlab run", description="Run a pack's scenarios for one adapter to sealed envelopes "
                                                                     "(offline for the reference adapter; paid, explicitly authorized, for the model Actor)")
    parser.add_argument("--store", required=True, help="path of the trial store to write (created if missing)")
    parser.add_argument("--pack", required=True, help="pack id, see `faultlab packs`")
    parser.add_argument("--adapter", required=True, help="adapter id, see `faultlab adapters`")
    parser.add_argument("--scenario", action="append", default=None, help="scenario id (repeatable); default: every scenario of the pack")
    parser.add_argument("--k", type=int, default=1, help="repetitions per scenario (default 1)")
    parser.add_argument("--referee", choices=("legacy", "bookings", "none"), default="none",
                        help="who scores the task outcome: legacy (orders C1-C8) or bookings (H1-H8)")
    parser.add_argument("--name", default=None, help="batch name (default: pack and adapter)")
    parser.add_argument("--dollars", type=float, default=0.0, help="each trial's dollar bound (offline adapters spend 0)")
    parser.add_argument("--batch-dollars", type=float, default=None,
                        help="the batch's dollar cap; default: the trial bound times the number of trials, so every trial can be admitted")
    parser.add_argument("--model-calls", type=int, default=8, help="model-call cap per trial")
    parser.add_argument("--http-attempts", type=int, default=18, help="HTTP-attempt cap per trial")
    parser.add_argument("--wall-seconds", type=float, default=90.0, help="wall-clock cap per trial")
    parser.add_argument("--worlds", default=None, help="directory for the kernel's world files (default beside the store)")
    parser.add_argument("--bundle", default=None, help="also write the batch's envelopes as a bundle (zip) at this path")
    parser.add_argument("--model", default=None, help="model-actor only: the canonical model to run (provider:model), paid")
    parser.add_argument("--execute-live", action="store_true", help="model-actor only: authorize paid provider calls (needs the owner's .env)")
    parser.add_argument("--rule-policy", default=None, help="model-actor and claude-agent: a JSON recovery-rule policy run at the report gate")
    parser.add_argument("--advice-presentation", choices=("expectation", "requirement"), default="expectation",
                        help="model-actor and claude-agent: how the policy's advice is shown (requirement: as the report gate's enforced requirement)")
    args = parser.parse_args(argv)
    try:
        pack = load_pack(args.pack)
        adapter = build_adapter(args, trials=len(args.scenario or pack.scenarios) * args.k)
        if not adapter.supports(pack.pack_id):
            raise ValueError(f"Adapter {adapter.adapter_id} does not drive pack {pack.pack_id}")
        referee = build_referee(args.referee, pack.pack_id)
        scenario_ids = args.scenario or [scenario.scenario_id for scenario in pack.scenarios]
        caps = Caps(model_calls=args.model_calls, http_attempts=args.http_attempts, wall_seconds=args.wall_seconds, dollars=args.dollars)
        plans = [pack.plan(scenario_id, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version=PROTOCOL_VERSION,
                           caps=caps).model_copy(update={"repetition": RepetitionPolicy(k=args.k)}) for scenario_id in scenario_ids]
    except (PackError, AdapterError, ValueError, ImportError) as error:
        print(str(error), file=sys.stderr)
        return EXIT_REFUSED
    with TrialStore(args.store) as store:
        # The scheduler admits a trial only while measured plus reserved plus the trial's bound fits the batch cap, so a
        # multi-trial batch needs a cap of at least the bound times the trials (2026-10-25: one bound for both ran one trial).
        cap = args.batch_dollars if args.batch_dollars is not None else batch_dollars(args.dollars, len(plans) * args.k)
        batch = schedule(store, plans, name=args.name or f"{pack.pack_id} x {adapter.adapter_id}", caps=Caps(dollars=cap))
        worker = TrialWorker(store=store, referee=referee, database_dir=args.worlds)
        stopped = None
        try:
            asyncio.run(run_batch(store, batch.batch_id, worker, adapter))
        except AdmissionRefused as refusal:
            stopped = {"reason": refusal.reason, "detail": refusal.detail}
        except KeyboardInterrupt:                                     # raised once the worker has sealed the current trial
            stopped = {"reason": INTERRUPTED, "detail": "Ctrl-C; the trials left are still READY in the store"}
        envelopes = store.envelopes(batch_id=batch.batch_id)          # what was sealed, however the batch ended
        missing = not_run(store, batch.batch_id, stopped["reason"] if stopped else "NOT_SEALED")
        summary = store.summary(batch_id=batch.batch_id)
        if args.bundle and envelopes:
            manifest = store.export_bundle(args.bundle, name=batch.name, batch_id=batch.batch_id)
            summary["bundle"] = {"path": args.bundle, "bundle_id": manifest.bundle_id, "manifest_digest": manifest.manifest_digest}
    summary["batch_id"] = batch.batch_id
    summary["planned"], summary["not_run"], summary["stopped"] = sum(summary["attempts"].values()), missing, stopped
    ran = summary["planned"] - len(missing)
    summary["trials"] = [{"attempt_id": e.attempt.attempt_id, "scenario_id": e.plan.scenario_id, "execution": e.outcome.execution,
                          "task": e.outcome.task, "reason": e.attempt.terminal_reason,
                          "violations": [f.property_id for f in e.outcome.findings if f.result == "VIOLATION"],
                          "claims": e.outcome.claims.mismatches, "faults_triggered": e.outcome.exposure.all_required_triggered}
                         for e in envelopes]
    print(json.dumps(summary, indent=2, sort_keys=True))
    if stopped and stopped["reason"] == INTERRUPTED:
        print(f"Interrupted: {ran} of {summary['planned']} trials ran, {len(missing)} left", file=sys.stderr)
        return EXIT_INTERRUPTED
    if missing:
        why = f"{stopped['reason']}: {stopped['detail']}" if stopped else ", ".join(sorted({t["reason"] for t in missing}))
        print(f"Batch incomplete: {ran} of {summary['planned']} trials ran, {len(missing)} did not ({why})", file=sys.stderr)
        return EXIT_INCOMPLETE
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
