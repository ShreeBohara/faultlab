# v2 lab runtime: store, scheduler, worker

Stage 1, phase 1.5. `faultlab/lab` runs a plan to a sealed envelope on the v2 pieces: the pack
(1.3) names the world and the tools, the kernel (1.2) hosts the world, effectsafe (1.4) keeps the
journal, the envelope (1.1) is what comes out, the oracle (1.9) scores the claims. It is the
legacy `EpisodeRunner`, `LabStore` and coordinator loop rebuilt small, with scoring kept apart.

## The typed store (`faultlab/lab/store.py`)

One SQLite file: `plans` (content-addressed, immutable), `batches`, `attempts` and `envelopes`
(written once, protected by triggers). Every record is a validated model in and out; an envelope is
re-validated (`validate_structure`) on every read. An attempt's lifecycle only moves forward
(CREATED, READY, RUNNING, SETTLING, TERMINAL) and its plan never changes. `claim` hands the first
READY attempt to one worker in one transaction; `recover` closes every RUNNING or SETTLING
attempt as TERMINAL with the reason and no envelope, so a dead worker's trials are visible as
interrupted and never invented. `spent` adds what the sealed envelopes count for to the bound of
every open attempt. `measured.dollars` can hold more than measured money: a trial whose cost was not
measured counts at its limit, or at the sum of the costs its agent named when that is more
(`source_facts["usage"]["dollars_reported"]`, there when the agent reported its use; older records do
not have it). `measured.envelopes_without_measured_dollars` says how many trials that are.
`export_bundle` writes a batch as an envelope bundle (1.8).

## The scheduler (`faultlab/lab/scheduler.py`)

`schedule` expands plans by their repetition policy into READY attempts, repetition-major by
default (every scenario once before any scenario twice) or plan-major, and records the batch with
its caps. `Scheduler.next` claims the next attempt only if measured plus reserved plus the attempt's
own bound stays inside the batch caps; otherwise it raises `AdmissionRefused` and claims nothing. A
plan without a dollar bound cannot enter a dollar-capped batch. `run_batch` drives one worker
through a batch. A refusal is never quiet: `run_batch` raises `AdmissionRefused` (`reason`, and `detail`
with the numbers), the envelopes sealed before it are in the store, and `not_run` lists the planned
trials that did not run: those without an envelope, and those the worker refused before a world existed. `batch_dollars(bound, trials)` is the cap that admits every trial at its full bound.

## The worker (`faultlab/lab/worker.py`)

`TrialWorker.run(plan, attempt, adapter)`:

1. loads the pack the plan names and refuses a plan whose pack digest it cannot reproduce or whose
   adapter id the adapter does not carry (sealed as `INFRA_ERROR`, evidence unavailable, before any
   world exists);
2. allocates the trial's intent from the pack (identities derived from the attempt id), creates the
   world on the kernel through the transport, lends the adapter a `TrialSession` and runs it under
   the plan's caps (`asyncio.timeout` for wall seconds; model calls, HTTP attempts and dollars in the
   session; ticks and waits in the kernel);
3. settles the world (stop, decision tick, the observer horizon), then seals: orchestrator events
   (started, stopped, refused), the session's agent-visible events (invoked, response delivered,
   waited, rule step, claim), the kernel's evaluator events, the report verbatim, fault exposure
   (the plan's placement ids, the kernel's trigger facts, the not-triggered reason), cost, and the
   execution identity (pack digest, kernel tree digest, adapter digest, configuration digest).

How a run ended is recorded on the attempt: a cap reached, the wall cap, a protocol error (an
undeclared tool), an unsafe resend the journal refused, a request to stop (`STOPPED`, reason
`TASK_CANCELLED`), an adapter exception (`INFRA_ERROR`). Each leaves a sealed envelope.

A request to stop is Ctrl-C under `asyncio.run`, or `Task.cancel`. The worker seals the current trial and
then raises `asyncio.CancelledError`, so every loop over `worker.run` ends: `run_batch`, the repair and
unseen studies, the bookings draw. It asks the task whether a stop was requested instead of waiting for
the exception, which settles the cases an adapter could blur:

- an adapter that never awaits, or that swallows the cancellation, still ends the batch;
- a stop that arrives while a trial is being claimed seals that trial before the agent acts;
- a stop that arrives after the agent has finished keeps the trial's real result, and still ends the batch;
- a `CancelledError` from a task the adapter itself cancelled is the adapter's failure
  (`INFRA_ERROR`, `ADAPTER_ERROR:CancelledError`), and the batch goes on;
- the wall cap is not a stop: the trial ends as `WALL_CAP_REACHED`, and the batch goes on.

An adapter blocked in a call that never returns to the event loop stops when that call ends. A second Ctrl-C
does not wait: it can leave the current attempt open without an envelope, for `recover` to close.

Scoring is separate. A `Referee` (`score(envelope, context) -> Verdict(task, findings)`) reads the
sealed draft plus a `ScoringContext` (the trial's intent, what the agent was shown, the world's
decision and horizon snapshots, the kernel's fault records, usage; the snapshots are private and
never enter the envelope) and the final seal carries its task outcome and findings. Without one,
the execution is `PENDING_EVIDENCE` with the note `TASK_OUTCOME_UNSCORED`, exactly what the legacy
projection says of an episode without a verdict; a referee that fails leaves the same pending
outcome with the failure noted. The belief-versus-effect oracle fills the claim score for packs
that have one (orders).

For orders, `faultlab/referee/legacy.py` (`LegacyOrdersReferee`) runs the fixed checks C1 to C8 of
`backend/app/referee/checks.py` as a black box on the v2 evidence: it is the one module in
`faultlab` that imports the legacy `app`, lazily and on purpose, and it refuses a checker whose
digest is not the one the plan pinned. Each finding carries the checker digest as its property
version and cites the delivery events of the evidence the check named. No fixed check is
re-implemented or weakened; moving the checks themselves is still the rest of phase 1.3.

## The session (`faultlab/lab/session.py`)

The broker rebuilt on effectsafe. `call(tool, request)` prepares the intent in the journal (bytes
pinned; a key the pack already allocated is kept), journals the dispatch, sends through the
transport, reconciles the reply into the operation's outcome, and records what the agent was shown.
A read that is a write's declared `status_lookup` folds its evidence into that write's outcome
(`Journal.observe`). A reply that does not bind to the trial's own identities (the pack's
`validate_result`, for orders the legacy broker's rule) is never shown as evidence: the agent sees
`INVALID_SERVICE_RESPONSE`, the envelope keeps the reply's digest and the reason, and the call is
not retried blindly. One logical call makes up to two transport attempts on a transient refusal or
a lost reply, as the legacy broker did; a write the provider cannot recognise is never resent while
its effect is unknown (`UnsafeResend` propagates to the adapter). `wait(ticks)` advances the world's
clock. `model_call()` charges a model call before it is made. `submit(report)` records the report
exactly once, verbatim.

An adapter that prepares something first, such as a process, calls `agent_starts()` when the agent has
its task and `agent_ends()` when its report has arrived. The wall limit begins anew at each, the cost
holds only the seconds between them, and the event `agent_timed` shows the others. After `agent_ends()`
tool calls, waits and model calls are refused (`AgentHasEnded`; uncaught, the trial is `INFRA_ERROR`);
the report and costs can still be handed in.

## The transport (`faultlab/lab/transport.py`)

`KernelTransport` runs the world in-process on the kernel's `WorldStore` and `dispatch`. A lost
reply is decided, not raced: a reply delay the kernel declares beyond the session's timeout is a
timeout while the committed effect is already durable. The legacy lab's socket timeout against a
separate process, with its clock-drift checks, is what this replaces for simulator trials; an HTTP
transport to a running service is a later phase.

## Evidence

`backend/tests/v2/test_lab_worker.py`: a scripted orders agent runs all six development scenarios
through the worker and every envelope seals, scores `BELIEFS_TRUE` on the oracle, and reports every
scheduled fault as triggered; the lost reply (F1) is a timeout with one durable commit and a replay
on the resend; the transient refusal (F4) proves no effect twice and the third keyed send commits;
without a referee the execution is `PENDING_EVIDENCE`; a model-call cap, an adapter exception, a
silent adapter, an undeclared tool, a stale pack digest and a foreign adapter each end in a sealed
envelope with the reason; the store is typed, immutable and forward-only and recovers interrupted
attempts; a batch schedules in both orders, runs to envelopes, summarises and exports a bundle;
admission refuses the attempt that would exceed the batch's dollar cap and admits it again once the
earlier envelopes have measured their cost.

`backend/tests/v2/test_legacy_referee.py`: through the bridge, the scripted agent passes all eight
legacy checks on every development scenario (findings pinned to the checker digest, witnesses on
delivery events, oracle `BELIEFS_TRUE`); an agent that claims success after only a read is a
`VIOLATION` on the checks and a false belief on the oracle; the bridge refuses another pack, a
missing snapshot and a plan that pins a different checker.

## The run command

`python -m faultlab run` (options in `ADAPTERS.md`) prints one JSON summary. Besides `trials` (the ones that
ran) it always has `planned` (how many were scheduled), `not_run` (attempt id, scenario, lifecycle and
reason of each trial that did not run) and `stopped` (`reason` and `detail`, or null).

| Exit code | Meaning |
|---|---|
| 0 | every planned trial ran. Trial outcomes do not change the code: read `trials` |
| 2 | the request was refused (bad argument, unknown pack or adapter); nothing ran |
| 3 | a planned trial did not run: a cap stopped the batch, or the worker refused the trial before it started; one line on stderr says how many and why |
| 130 | Ctrl-C: the current trial is sealed as `STOPPED`, no other starts, and one line on stderr says how many ran and how many are left |

After Ctrl-C everything sealed before it is valid, the summary (and the bundle, if asked for) covers it, and the trials
left stay `READY` in the store. There is no resume command yet.

Evidence: `backend/tests/v2/test_run_command.py`; `backend/tests/v2/test_interrupt.py` (a real SIGINT to
the command in its own process, and each case above).

## Other commands

`python -m faultlab store <trials.sqlite3> [--batch <id>]` prints a store's summary;
`python -m faultlab replay <bundle or store> --attempt <id> --store <out> [--scenario <id>] [--cut-at n]` re-runs a recorded trial into a fresh world (`EVIDENCE.md`).
