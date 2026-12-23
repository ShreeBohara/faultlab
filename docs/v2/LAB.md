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
undeclared tool), an unsafe resend the journal refused, a request to stop, or a failure. Each leaves a sealed envelope.

| What happened | `execution` | `terminal_reason` | Also in the record |
|---|---|---|---|
| a user's own agent crashed | `COMPLETED`, and judged (`PENDING_EVIDENCE` without a referee) | `AGENT_ERROR:<type> (<file>, line n): <message>` | event `agent_failed` with the type, message and place |
| the lab may have run another agent's helper file (only an agent given as a function) | `INFRA_ERROR`, never scored | `ADAPTER_ERROR:AgentError` | note `OTHER_AGENTS_FILE`; event `agent_failed` without a place |
| a file of an agent named by its path changed during the batch: noticed before anything of it runs, or for a helper from another folder, such as `src/`, when it is imported | `INFRA_ERROR`, never scored | `ADAPTER_ERROR:FilesChanged` | note `FILES_CHANGED`; event `agent_failed` with a sentence that names the file |
| the process of an agent named by its path did not get ready: its file took more than 120 seconds to load, or Python could not be started | `INFRA_ERROR` | `ADAPTER_ERROR:AgentNotReady` | |
| the record cannot hold the report | `COMPLETED`, and judged as having no report | `AGENT_ERROR:ReportNotRecorded: ...` | note `REPORT_NOT_RECORDED` |
| a built-in adapter raised an error, cancelled itself or exited | `INFRA_ERROR` | `ADAPTER_ERROR:<type>` | |
| a request to stop | `STOPPED` | `TASK_CANCELLED` | |

Older stores hold a crash of a user's own agent as `INFRA_ERROR` with `ADAPTER_ERROR:AgentError`. The report reads both.

A request to stop is Ctrl-C under `asyncio.run`, or `Task.cancel`. The worker seals the current trial and
then raises `asyncio.CancelledError`, so every loop over `worker.run` ends: `run_batch`, the repair and
unseen studies, the bookings draw. It asks the task whether a stop was requested instead of waiting for
the exception, which settles the cases an adapter could blur:

- an adapter that never awaits, or that swallows the cancellation, still ends the batch;
- a stop that arrives while a trial is being claimed seals that trial before the agent acts;
- a stop that arrives after the agent has finished keeps the trial's real result, and still ends the batch;
- a `CancelledError` from a task the adapter itself cancelled is the adapter's failure
  (`INFRA_ERROR`, `ADAPTER_ERROR:CancelledError`), and the batch goes on. In a user's own agent it is a crash like any other
  (`AGENT_ERROR:CancelledError`);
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
holds only the seconds between them, and the event `agent_timed` shows the others. `agent_prepares(seconds)` and
`agent_ends(seconds)` give the preparation and the ending a limit of their own instead. After `agent_ends()`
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

```bash
faultlab run --pack bookings.move_with_hold/v1 --agent my_agent.py:agent --k 3 --store trials.sqlite3
faultlab report trials.sqlite3 --out report.md
```

In a checkout, `python -m faultlab` stands for `faultlab`.

- **Who runs:** exactly one of `--agent FILE:FUNCTION` (your own agent) and `--adapter ID` (a built-in one). The file named on the
  command line is the only code it chooses; a store, a bundle or a request never chooses code.
- **How your agent runs:** in a new process for each trial, which ends with the trial, together with the threads and programs the agent
  started (only a program that the agent puts into a session of its own goes on). Nothing is kept in memory from one trial to the
  next: no client, no cache, no counter. The top level of your file runs once at the start and once more for each trial, so make no
  paid calls there. This way does not work on Windows yet; there, give the function to the [pytest plugin](TESTING.md).
- **If you save a file during the run:** a trial that would have other code than an earlier one is not scored, and the page names the
  file. This covers the Python files that the agent imports. Files that it only reads, such as `prompt.txt`, are not compared.
- **Who scores:** the task's own fixed checks, without being asked. `--referee none` leaves every trial unscored, and such a run never
  ends with 0.
- **What it prints:** a summary to read: one line per case (how many of its trials went wrong, which rules they broke) and the
  result. `--json` prints JSON instead. Whatever the agent prints goes to the error output, so it never ends up in the JSON; this
  holds for `print`, for C libraries and for programs the agent starts.
- **Limits of one trial:** 8 model calls, 18 requests (`--model-calls`, `--http-attempts`). With `--agent` there is no money limit
  unless you set `--dollars`, and `--model` only writes the model's name into the record.
- **Time:** the rules allow 90 seconds per trial whatever the run allows. An own agent is cut off after 180 (`--wall-seconds`), twice
  that time: an agent that is only slow then finishes, and the result says "too slow" next to everything else it did. Starting its
  process, loading its file (120 seconds at most) and ending the process (30) are not the agent's time. A built-in agent keeps 90.
- **Giving up:** an agent that reports the task as unresolved broke no rule, but the task was not done, so it counts as a problem.
  `--allow-unresolved CASE` (repeatable, or `all`) accepts it.

| Exit code | Meaning |
|---|---|
| 0 | every planned trial ran, was scored, and nothing was found |
| 1 | never used by the command: Python ends with 1 when a program crashes, so 1 means that FaultLab itself failed |
| 2 | the request was refused (bad argument, unknown task, an agent that cannot be loaded, a path that is no store); nothing ran |
| 3 | incomplete: a planned trial did not run, or some have no result and nothing wrong was found (not scored, not judged, or the planned fault never happened) |
| 4 | problems found: the agent broke a rule, passed a limit, gave up, crashed, or was too slow |
| 130 | Ctrl-C: before the first trial, nothing ran; later, the current trial is sealed as `STOPPED`, no other starts, and one line on stderr says how many ran and how many are left |

A trial that did not run always gives 3, also when others showed problems; `problems` in the JSON still counts them.
You often see this when an agent passes `--dollars`: once a trial has used up the money of the whole run, the others do not start. The
result says PROBLEMS FOUND, and the exit code is 3.

The JSON is the store's summary plus `planned` (how many trials were scheduled), `trials` (the ones that ran, each with its
`verdict`), `not_run` (attempt id, scenario, lifecycle and reason of each trial that did not), `stopped` (`reason` and `detail`, or
null), `problems` (how many trials went wrong) and `exit_code`.

After Ctrl-C everything sealed before it is valid, the result (and the bundle, if asked for) covers it, and the trials left stay
`READY` in the store. There is no resume command yet.

### The verdict of a trial

One function decides it for the command, the report and the pytest plugin: `problems_of` in `faultlab/view/judge.py`. It never changes
the record.

| Verdict | Meaning | Counts as |
|---|---|---|
| fine | scored, no rule broken, the planned fault happened | fine |
| broke a rule | a check failed, or the report is false | a problem |
| too slow | time is all that went wrong | a problem |
| passed a limit | the agent passed a limit that you set (`--dollars`, or a smaller `--model-calls` or `--wall-seconds`), and no fixed rule covers it | a problem |
| gave up | the agent reported the task as unresolved | a problem, unless allowed |
| reported something false | no fixed rule was broken, but the oracle found that the report is not true, and no rule covers it | a problem |
| crashed | the agent's own code raised an error; rules broken only because it left no report are named, but not counted as mistakes of their own | a problem |
| not judged | it failed, but FaultLab had stopped work of an earlier trial, which can break a client the agent keeps; or another agent's helper file was in use. Both can only happen to an agent given as a function | no result |
| not tested | nothing went wrong, but the planned fault did not happen: the agent never made the request it waits for, or that request was turned down | no result |
| not scored, stopped, did not run | there is no verdict; "not scored" also when a file of the agent changed during the run, or its process did not get ready | no result |

Evidence: `backend/tests/v2/test_run_own_agent.py`; `backend/tests/v2/test_run_command.py`; `backend/tests/v2/test_interrupt.py` (a
real SIGINT to the command in its own process, and each case above).

## The report

`faultlab report <trials.sqlite3> [--batch <id>] [--out report.md] [--allow-unresolved CASE]` writes one batch, the last one by default,
as Markdown: the result, what to fix first (one point per mistake, the most harmful first, each with a correct way; "Repeated" means more
than once in the same case), and for each case the planned fault, how often it happened, the agent's calls with what it was told and what
really happened, the world and the used limits when the agent stopped, its report against the truth, and each broken rule in a sentence.
The trials that failed come first. The page ends with what the result does not prove. It exits 0 when it wrote the report, whatever
the report says, and 2 when it could not.

- It is made in two steps: `faultlab/view/story.py` tells a sealed trial as plain data, and `faultlab/report.py` writes that down. The
  dashboard can show the same story. The names of cases, faults and rules are in `faultlab/view/names.py`, not in the packs, so a
  better sentence does not change a task's fingerprint.
- Reading changes no byte of the store or of the files beside it, also while a run is writing to it. A record that was changed after it was
  sealed is refused. The records are checked by their own seals and not by today's models.
- The same store gives the same page, byte for byte, on any computer.
- Text from the agent stands in backticks, so it cannot become a heading, a table, a link or HTML. Folders are shortened: `~/…/file`.
- What was not measured says "not measured", never 0. When the agent named only some of its costs, the page says "at least".
- A damaged store is refused in one sentence.

Evidence: `backend/tests/v2/test_report.py`.

## Other commands

`faultlab store <trials.sqlite3> [--batch <id>]` prints a store's summary as JSON and changes nothing in the store.
`faultlab --version` names the versions of faultlab, effectsafe and Python.

`faultlab replay <bundle or store> --attempt <id> --store <out> [--scenario <id>] [--cut-at n]` re-runs a recorded orders trial into a
fresh world (`EVIDENCE.md`). It refuses bookings: replaying such a trial can part from the record although nothing changed.

An installed FaultLab leaves out what needs the repository: `study`, `project`, `oracle` and the adapters `model-actor`, `pack-actor`
and `claude-agent`. Python must find FaultLab's own `taskpacks` and `effectsafe`: with a folder of the same name in front of them the
command refuses to run.
