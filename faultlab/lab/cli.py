"""``faultlab run``: run an agent on the cases of a task, score every trial, and say what went wrong.

The agent is the user's own (``--agent my_agent.py:agent``) or a registered one (``--adapter``). Every trial is a plan the
scheduler admits under the batch caps, a world on the kernel in this process, and an envelope in the trial store. The task's own
fixed checks score it unless ``--referee none`` says otherwise. Only the owner's paid adapters call a provider, and only with
``--execute-live``; a user's own agent runs its own code and pays its own bills.

Exit codes: 0 when every planned trial ran, was scored and showed no problem; 4 when the agent did something wrong or passed a limit; 3 when a
planned trial did not run, or has no result and nothing wrong was found; 2 when the request was refused before anything ran; 130
after Ctrl-C, which seals the current trial as STOPPED and starts no other. 1 is never used: Python ends with it when a program
crashes, so 1 always means that FaultLab itself failed.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import io
import json
import math
import os
from pathlib import Path
import shlex
import sqlite3
import sys

from faultlab.adapters import AdapterError, adapter_ids, load_adapter
from faultlab.adapters.registry import REPOSITORY_ONLY
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, RepetitionPolicy
from faultlab.lab.scheduler import AdmissionRefused, batch_dollars, not_run, run_batch, schedule
from faultlab.lab.store import TrialStore
from faultlab.lab.worker import TrialWorker
from faultlab.packs import PackError, load_pack
from faultlab.report import summary as text_summary
from faultlab.view import judge
from faultlab.view.reading import one_line, records_of, same_file, store_problem
from faultlab.view.story import BatchStory, tell_batch

PROTOCOL_VERSION = "faultlab/v2"
INTERRUPTED = "INTERRUPTED"
EXIT_REFUSED = 2                      # also argparse's own code for bad arguments
EXIT_INCOMPLETE = 3
EXIT_PROBLEMS = 4                     # not 1: Python ends with 1 when FaultLab itself crashes, and nobody may confuse the two
EXIT_INTERRUPTED = 130                # the shell's code for a command ended by SIGINT

REFEREES = {"orders.upgrade_then_confirm/v1": "legacy", "bookings.move_with_hold/v1": "bookings"}      # each task's own fixed checks
# The rules allow 90 seconds per trial. An agent of one's own gets twice that before it is cut off: an agent that is only slow then
# finishes, and the report can say "too slow" beside what else it did, instead of ending in the middle without a report.
WALL_SECONDS, AGENT_WALL_SECONDS = 90.0, 180.0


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
    if getattr(args, "agent", None):
        if args.execute_live or args.rule_policy is not None or args.advice_presentation != "expectation":
            raise ValueError("--execute-live, --rule-policy and --advice-presentation belong to the model adapters, not to --agent")
        from faultlab.agents import load_agent
        return load_agent(args.agent, model=args.model)
    policy = load_rule_policy(getattr(args, "rule_policy", None))
    presentation = getattr(args, "advice_presentation", None) or "expectation"
    if args.adapter not in REPOSITORY_ONLY or args.adapter not in adapter_ids():
        if args.adapter in adapter_ids() and (args.model or args.execute_live or policy is not None or presentation != "expectation"):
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


@contextmanager
def results_only_on_stdout(*, own_process: bool):
    """Give the place where the result is written, and send everything else that is printed to the error output.

    An agent may print, from Python, from a library in C or from a program it starts. Its words would end up inside the JSON. So
    from before the agent is loaded, ``print`` and the standard output itself both lead to the error output. When this process
    ends with the command it stays that way: a thread the agent left behind could still print after the result.
    """
    before, saved = sys.stdout, None
    try:
        real = before.fileno() == 1
    except (AttributeError, OSError, ValueError):      # a test's or a notebook's own object: there is no file behind it
        real = False
    out = before
    if real:
        before.flush()
        saved = os.dup(1)
        out = io.TextIOWrapper(os.fdopen(os.dup(saved), "wb"), encoding=before.encoding, errors=before.errors)
        try:
            os.dup2(2, 1)
        except OSError:                                # there is no error output either
            nowhere = os.open(os.devnull, os.O_WRONLY)
            os.dup2(nowhere, 1)
            os.close(nowhere)
    sys.stdout = sys.stderr if sys.stderr is not None else io.StringIO()
    try:
        yield out
    finally:
        out.flush()
        if not own_process:
            sys.stdout = before
            if saved is not None:
                os.dup2(saved, 1)
        if saved is not None:
            os.close(saved)
            out.close()


def exit_code(story: BatchStory) -> int:
    """What the command ends with, from what the trials showed (Ctrl-C aside)."""
    if story.count(judge.NOT_RUN):
        return EXIT_INCOMPLETE
    if story.count(*judge.MISTAKES):
        return EXIT_PROBLEMS
    return 0 if story.clean else EXIT_INCOMPLETE


def _check_numbers(args) -> None:
    """One sentence for every number that makes no sense, before anything is loaded or written."""
    if args.k < 1:
        raise ValueError(f"--k is how often each case runs, so it must be at least 1, not {args.k}")
    for name in ("dollars", "batch_dollars"):
        value = getattr(args, name)
        if name == "dollars" and args.adapter in REPOSITORY_ONLY:
            continue                                   # a paid run needs more than this, and build_adapter says so
        if value is not None and not (math.isfinite(value) and value >= 0):
            advice = ". Leave it out for an agent without a money limit" if args.agent and name == "dollars" else ""
            raise ValueError(f"--{name.replace('_', '-')} must be an amount of 0 or more, not {value}{advice}")
    if args.agent and args.batch_dollars is not None and args.dollars is None:
        raise ValueError("--batch-dollars needs --dollars too: without a limit for one trial nobody can tell whether the next one still fits")
    if not (math.isfinite(args.wall_seconds) and args.wall_seconds > 0):
        raise ValueError(f"--wall-seconds must be a time above 0, not {args.wall_seconds}")
    for name in ("model_calls", "http_attempts"):
        if getattr(args, name) < 0:
            raise ValueError(f"--{name.replace('_', '-')} must be 0 or more, not {getattr(args, name)}")


def _parser() -> argparse.ArgumentParser:
    here = set(REPOSITORY_ONLY) <= set(adapter_ids())

    def owner(text: str) -> str:                       # only the paid adapters use it, and an installed FaultLab has none
        return text if here else argparse.SUPPRESS

    parser = argparse.ArgumentParser(
        prog="faultlab run", description="Run an agent on the cases of a task, score every trial, and say what went wrong.",
        epilog="Exit codes: 0 no problem found; 4 problems found; 3 a trial did not run or has no result; 2 refused, nothing ran; "
               "130 stopped with Ctrl-C; 1 FaultLab itself failed.")
    parser.add_argument("--store", required=True, help="the file that keeps every trial (created if missing)")
    parser.add_argument("--pack", required=True, help="the task, see 'faultlab packs'")
    who = parser.add_mutually_exclusive_group(required=True)
    who.add_argument("--agent", default=None, metavar="FILE:FUNCTION", help="your own agent, such as my_agent.py:agent; each trial runs it in a new process")
    who.add_argument("--adapter", default=None, metavar="ID", help="a built-in agent, see 'faultlab adapters'")
    parser.add_argument("--scenario", action="append", default=None, metavar="CASE", help="run only this case (repeatable); default: every case of the task")
    parser.add_argument("--k", type=int, default=1, help="how often each case runs (default 1)")
    parser.add_argument("--json", action="store_true", help="print the result as JSON instead of a summary to read")
    parser.add_argument("--allow-unresolved", action="append", default=[], metavar="CASE",
                        help="giving up on this case is no problem (repeatable), or 'all'")
    parser.add_argument("--referee", choices=("legacy", "bookings", "none"), default=None,
                        help="who scores: the task's own fixed checks by default (legacy: orders C1-C8; bookings: H1-H8); none leaves every trial unscored")
    parser.add_argument("--name", default=None, help="a name for this batch (default: the task and the agent)")
    parser.add_argument("--dollars", type=float, default=None,
                        help="money limit of one trial, from the costs the agent reports; with --agent there is none by default")
    parser.add_argument("--batch-dollars", type=float, default=None,
                        help="money limit of the whole batch; default: the limit of one trial times the number of trials")
    parser.add_argument("--model-calls", type=int, default=8, help="model calls allowed per trial (default 8)")
    parser.add_argument("--http-attempts", type=int, default=18, help="tool requests allowed per trial (default 18)")
    parser.add_argument("--wall-seconds", type=float, default=None,
                        help=f"time limit of one trial (default {AGENT_WALL_SECONDS:g} with --agent, else {WALL_SECONDS:g}; the rules allow 90 in any case); "
                             "loading the file of --agent does not count, and may take 120")
    parser.add_argument("--worlds", default=None, help="folder for the simulated world's own files (default: beside the store)")
    parser.add_argument("--bundle", default=None, help="also write the batch as a bundle (zip) at this path")
    parser.add_argument("--model", default=None, help="with --agent: the name of the model it uses, for the record only"
                                                      + ("; with a model adapter: the model to run, paid" if here else ""))
    parser.add_argument("--execute-live", action="store_true", help=owner("model adapters only: authorize paid provider calls (needs the owner's .env)"))
    parser.add_argument("--rule-policy", default=None, help=owner("model-actor and claude-agent: a JSON recovery-rule policy run at the report gate"))
    parser.add_argument("--advice-presentation", choices=("expectation", "requirement"), default="expectation",
                        help=owner("model-actor and claude-agent: how the policy's advice is shown (requirement: as the report gate's enforced requirement)"))
    return parser


def main(argv=None, *, own_process: bool | None = None) -> int:
    """Run the command. ``own_process`` says that the process ends with it (see ``results_only_on_stdout``)."""
    args = _parser().parse_args(argv)
    own = args.agent is not None
    if args.wall_seconds is None:
        args.wall_seconds = AGENT_WALL_SECONDS if own else WALL_SECONDS
    if args.dollars is None and not own:
        args.dollars = 0.0
    with results_only_on_stdout(own_process=argv is None if own_process is None else own_process) as out:
        return _run(args, out)


def _run(args, out) -> int:
    try:
        pack = load_pack(args.pack)
        cases = [scenario.scenario_id for scenario in pack.scenarios]
        if unknown := sorted(set(args.allow_unresolved) - {*cases, "all"}):
            raise ValueError(f"--allow-unresolved names no case of {pack.pack_id}: {', '.join(unknown)}. Its cases: {', '.join(cases)}")
        _check_numbers(args)
        if problem := store_problem(args.store):
            raise ValueError(problem)
        if args.bundle and Path(args.bundle).is_dir():
            raise ValueError(f"{args.bundle} is a folder. Name a file for the bundle")
        if args.bundle and same_file(args.bundle, args.store):
            raise ValueError("--bundle names the trial store itself; the bundle needs a file of its own")
        referee = build_referee(args.referee or REFEREES.get(pack.pack_id, "none"), pack.pack_id)
        # The task and its checks are loaded by now, so nothing in the agent's folder can take their place.
        adapter = build_adapter(args, trials=len(args.scenario or pack.scenarios) * args.k)
        if not adapter.supports(pack.pack_id):
            raise ValueError(f"Adapter {adapter.adapter_id} does not drive pack {pack.pack_id}")
        scenario_ids = args.scenario or cases
        caps = Caps(model_calls=args.model_calls, http_attempts=args.http_attempts, wall_seconds=args.wall_seconds, dollars=args.dollars)
        plans = [pack.plan(scenario_id, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version=PROTOCOL_VERSION,
                           caps=caps).model_copy(update={"repetition": RepetitionPolicy(k=args.k)}) for scenario_id in scenario_ids]
    except (PackError, AdapterError, ValueError, ImportError) as error:
        print(one_line(str(error)), file=sys.stderr)   # it can hold what the agent's own file says
        return EXIT_REFUSED
    except KeyboardInterrupt:                          # an agent's file can take long to load
        print("Interrupted before the first trial: nothing ran", file=sys.stderr)
        return EXIT_INTERRUPTED
    except sqlite3.Error as error:                     # the only database read before the store is the owner's spend ledger
        print(f"The spend ledger cannot be read ({error}), so no paid run starts", file=sys.stderr)
        return EXIT_REFUSED
    try:
        opened = TrialStore(args.store)
    except (OSError, sqlite3.Error) as error:
        print(f"The trial store {args.store} cannot be opened: {error}", file=sys.stderr)
        return EXIT_REFUSED
    with opened as store:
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
        allowed = True if "all" in args.allow_unresolved else args.allow_unresolved
        story = tell_batch(records_of(store, batch.batch_id), allow_unresolved=allowed)
        if args.bundle and envelopes:
            manifest = store.export_bundle(args.bundle, name=batch.name, batch_id=batch.batch_id)
            summary["bundle"] = {"path": args.bundle, "bundle_id": manifest.bundle_id, "manifest_digest": manifest.manifest_digest}
    summary["batch_id"] = batch.batch_id
    summary["planned"], summary["not_run"], summary["stopped"] = sum(summary["attempts"].values()), missing, stopped
    ran = summary["planned"] - len(missing)
    interrupted = bool(stopped) and stopped["reason"] == INTERRUPTED
    code = EXIT_INTERRUPTED if interrupted else exit_code(story)
    told = {trial.attempt_id: trial for trial in story.trials}
    summary["exit_code"], summary["problems"] = code, sum(trial.wrong for trial in story.trials)
    summary["trials"] = [{"attempt_id": e.attempt.attempt_id, "scenario_id": e.plan.scenario_id, "execution": e.outcome.execution,
                          "task": e.outcome.task, "reason": e.attempt.terminal_reason,
                          "violations": [f.property_id for f in e.outcome.findings if f.result == "VIOLATION"],
                          "claims": e.outcome.claims.mismatches, "faults_triggered": e.outcome.exposure.all_required_triggered,
                          "verdict": told[e.attempt.attempt_id].verdict}
                         for e in envelopes]
    if args.json:
        out.write(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    else:
        name = shlex.join([str(args.store), *(part for case in dict.fromkeys(args.allow_unresolved) for part in ("--allow-unresolved", case))])
        out.write(text_summary(story) + f"\nThe whole story:  faultlab report {name}\n"
                                        f"As a file:        faultlab report {name} --out report.md\n")
    if interrupted:
        print(f"Interrupted: {ran} of {summary['planned']} trials ran, {len(missing)} left", file=sys.stderr)
    elif missing:
        why = f"{stopped['reason']}: {stopped['detail']}" if stopped else ", ".join(sorted({t["reason"] for t in missing}))
        print(f"Batch incomplete: {ran} of {summary['planned']} trials ran, {len(missing)} did not ({why})", file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
