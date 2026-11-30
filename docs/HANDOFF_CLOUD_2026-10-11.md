> **Superseded on 2026-11-29 by [SOURCE_OF_TRUTH.md](../SOURCE_OF_TRUTH.md); kept as history.**

# Handoff to the cloud session (2026-10-11, ~17:20 UTC)

The owner's local plan limit was about to end, so the working Claude session moved to a Claude Code
cloud session. This file is what that session (and any later local session) must know beyond the
code and git history. It wins over older handoff files where they conflict; `CURRENT_STATUS.md`
remains the ledger of record.

## Where things are

| Thing | Where | Reachable from the cloud? |
|---|---|---|
| Source of truth | GitHub `main` (`https://github.com/ShreeBohara/faultlab`) | yes |
| Working clone on the owner's Mac | `~/FaultLab/faultlab`, branch `backup/part2-2026-09-22` (GitHub `main` is fast-forwarded from it) | no |
| Archive folder (never checkout/commit/reset/stash/clean there) | `~/Desktop/Coreweave_AGI_Hackthon/faultlab` | no |
| Paid-run folders | `~/FaultLab_Runs/<date>/...` (the Claude Actor screen: `~/FaultLab_Runs/2026-10-11/claude-actor-screen`) | no |
| Backups | `~/FaultLab_Backups/...` | no |
| Machine-wide spend ledger | `~/.faultlab/spend-ledger.sqlite3` | no |
| Credentials | `~/FaultLab/faultlab/.env` only, placed by the owner | no, and never copied anywhere |
| The plan | `~/Desktop/Coreweave_AGI_Hackthon/FaultLab_Plan_2026-10-10/` (7 stages, 62 phases, 6 gates); the Stage 1 table is repeated below | no |

## Standing rules (unchanged)

- Never print, copy, paste or commit credentials; keys live only in the owner's `.env`.
- Never open `backend/app/referee/checks.py`, `artifacts/heldout2/`, `audit/promotion.json`,
  `audit/final-audit*.json`. Never tune on private or held-out data. Never weaken C1 to C8, gates
  or thresholds. Never delete `artifacts/` or the runs folders.
- Never run two agents on the repo at once. Never edit `backend/app` while a paid run is going.
- Paid runs need a declaration with a sha256, caps, stop rules and a ledger entry; the cloud session
  cannot run paid studies (no key, no local lab), so it does offline work only.
- Secret-scan before every commit; commits end with `Co-Authored-By: Claude Fable 5.1 <noreply@anthropic.com>`.
- Plain, short explanations for the owner; plan by phases, not dates; evidence over narrative; no
  partial-completion claims.

## State at the move

- Stage 0 is done (0.1 to 0.8, 0.7 optional). Stage 1 has first cuts of 1.1, 1.2, 1.4, 1.8, 1.9 and
  1.10 (see `docs/v2/README.md`). The Claude Actor screen phase A is written up in
  `docs/CLAUDE_ACTOR_SCREEN_2026-10-11.md`.
- **Phase B of the screen is running unattended on the Mac** (36 studies, nine rounds of four models,
  declared in the run folder's `DECLARATION.phase-b.json`, sha256
  `e56521f9fc4c6bc64979410f77faf7ecc4f4b0b6582f08843d28395689af6286`; about 22 minutes per round;
  expected to end around 19:45 UTC on 2026-10-11). A wrap-up script (`phase_b_wrapup.sh`, parented
  to launchd) waits for the loop, runs both clock-drift checks per store, regenerates the
  leaderboard, runs the per-run and pooled reports, backs the run folder up, secret-scans, and
  **commits the read-outs to GitHub `main` under `artifacts/claude-actor-screen-2026-10-11/phase-b/`**
  through a temporary worktree. If that folder has not appeared on `main` by 21:00 UTC, the owner
  has to look at `~/FaultLab_Runs/2026-10-11/claude-actor-screen/phase_b_wrapup.log` on the Mac.
- Measured cost so far: phase A $2.70; phase B about $0.60 per round of four (Opus is most of it).
  The owner authorized spending the Claude promotional credit (about $200, expiring 2026-10-16) at
  Claude's judgment; the lab's monthly cap for these driver processes was raised to 400 by that
  authorization (the ledger records every reservation).

## What the cloud session does next

1. Pull `main` now and then; when `artifacts/claude-actor-screen-2026-10-11/phase-b/` lands, write
   the phase B findings with the pre-registered read-outs from the declaration, nothing else:
   per model, violations and completions out of 180 with 95% Wilson intervals, per case out of 30;
   per model, the fraction of stale-read trials where the fault could not fire; the three phase-A
   observations each marked supported / not supported / mixed; the two-sided Fisher test per Claude
   model against the pooled DeepSeek control (p below 0.017 counts as notable after Bonferroni);
   measured cost per model. `pooled.txt`/`pooled.json` and `report.txt` carry the numbers,
   `leaderboard.md` the intervals, `clock-drift.json` the after-run checks (every study must show
   `drifted: 0` and exit 0 for the read-out to count; otherwise report the affected studies as
   excluded, with the reason). Put the write-up in `docs/CLAUDE_ACTOR_SCREEN_2026-10-11.md`
   (a "Phase B" section) and add the ledger line to `CURRENT_STATUS.md` from
   `LEDGER.phase-b.auto.json` (measured) plus the declaration's reserved bounds.
2. Continue Stage 1 offline. Next in order of value: **1.3 the task-pack interface** (design notes
   below), then 1.5 (trial worker, scheduler, typed store), 1.6 (adapter interface and registry),
   1.7 (CLI, pytest plugin, CI action), the rest of 1.8/1.9/1.10, 1.11, 1.12. Run
   `./scripts/setup.sh --backend-only` then `./scripts/test.sh backend` (Python 3.12); the v2 tests
   are `backend/tests/v2` (75 passed, 1 skipped at the move).
3. Keep the commit discipline: small commits, tests with each piece, docs in `docs/v2/`, and push to
   `main` (the owner authorized publishing on 2026-10-11; see `PUBLISHING.md`).

### 1.3 design notes (worked out before the move, not yet coded)

- `faultlab/packs/base.py`: `Scenario` (scenario_id, label, description, fixture_id, the kernel-form
  `fault_spec`, a derived v2 `FaultSchedule` using the same placement mapping as
  `faultlab/evidence/legacy.py`, expected_class), `PropertySpec` (property_id, title, family,
  severity; families and severities as in `CHECK_FAMILIES`), `PropertySet` (properties plus the
  pinned sha256 of the checker file, computed from bytes, never by reading it), and `TaskPack`
  (pack_id, version, handler factory, business router, intent and report models, effectsafe
  `ToolContract` per tool, hooks, fixtures, scenarios, properties, optional diagnostics;
  `manifest()` as declarative JSON, `digest()` over it, `plan(scenario_id, agent, environment,
  protocol_version, caps)` building a `TrialPlan`).
- `faultlab/packs/orders/pack.py`: the orders instance. Tools: `get_order` and
  `get_operation_status` are reads; `update_order` is a keyed write (client key in the payload,
  mismatch is a conflict, async commit, status via `get_operation_status`, VERSION_CONFLICT and
  IDENTITY_CONFLICT prove no effect); `send_confirmation` is a keyed write committed on ack.
  Hooks: the legacy four. Scenarios: the six development cases, copied from
  `audit/development.json` (public development split; promotion and final-audit stay private).
  Properties: C1 to C8 with the public one-liners from `PUBLIC_INVARIANTS` in
  `backend/app/agents/explorer.py`.
- `faultlab/packs/registry.py` and a `packs` subcommand in `faultlab/__main__.py`.
- `backend/tests/v2/test_pack_conformance.py`, parameterized over the registry: manifest
  round-trip and stable digest; handler pack_id and fixtures agree; every scenario's fixture is
  known, its fault_spec passes `validate_schedule`, and the kernel creates a world for it; every
  placement names a declared tool; hooks and property ids unique; keyed writes name a read tool
  for status; `plan()` yields a valid `TrialPlan`. Orders parity: scenarios equal the legacy
  development manifest, hooks equal the legacy `HOOKS`, tools equal the legacy `Tool` literal,
  the report model's JSON schema equals the legacy `TaskReport`'s, the properties digest equals
  the sha256 of `backend/app/referee/checks.py` computed in the test.

## Progress log of the cloud session (2026-10-11, from ~17:15 UTC)

Each item is a commit on `main` with its tests and a page in `docs/v2/`; the v2 suite went from
75 to 114 passed. Nothing paid ran. The phase B artifacts had not appeared on `main` while this
was written (checked repeatedly); the phase B write-up and ledger line are still open.

- **1.3** `TaskPack` interface, the orders declaration (public development split, legacy hooks and
  tools, C1 to C8 pinned to the checker's sha256 without reading it), registry, `faultlab packs`,
  conformance tests with orders parity (`PACKS.md`).
- **1.5** `TrialStore`, scheduler with batch-cap admission, `TrialWorker`, `TrialSession` on
  effectsafe, in-process `KernelTransport` where a lost reply is decided by the declared delay, not
  raced (`LAB.md`). The legacy orders checks run behind the v2 `Referee` protocol through
  `faultlab/referee/legacy.py`, called as a black box and refused unless their digest is the one the
  plan pinned. The session refuses replies that do not bind to the trial's identities (the legacy
  broker's rule, ported). effectsafe: a key already in the payload is kept; `Journal.observe` folds
  a status read into the write it reports on.
- **1.6 (first cut)** adapter interface and registry, `reference-orders` (the legacy B1 control
  on the session; passes C1 to C8 on every development scenario), `faultlab run` and
  `faultlab adapters` (`ADAPTERS.md`). Then, on the owner's choice, `model-actor`: the legacy
  Actor prompt loop on the session (same prompt hash, same turn message, v4 indexed evidence,
  same retry and final-turn rules), tested with a scripted provider; a live run is
  `faultlab run --adapter model-actor --model <provider:model> --execute-live --dollars <bound>`
  on the Mac, under a declaration. Not done: native smolagents and local `decide()` adapters, and
  recovery policies through the session.
- **1.7 (first cut)** the pytest plugin (`faultlab_lab`, `assert_clean`), a CI job that runs every
  orders scenario twice with the reference adapter and the fixed checks and fails on any problem,
  `faultlab run --bundle` (`TESTING.md`).
- **1.8 (second part)** replay of recorded inputs in a fresh world with divergence stop and cut-point
  continuation (`EVIDENCE.md`). A `faultlab run` bundle reads into the bench leaderboard.
- Repair: `backend/tests/v2/test_bundles.py` shared its basename with the incident-evidence module
  and broke collection of the full backend suite (`./scripts/test.sh backend` failed at collection
  on `main` before this session); renamed to `test_envelope_bundles.py`.
- Full backend suite in the cloud container (after 1.8): 2,490 passed, 9 skipped, 11 failed in
  44 minutes. All 11 are the native smolagents child-process path (`tests/native_agents`, the
  native incident-evidence cases): the child answers `NATIVE_AGENT_EOF` instead of running. The
  same tests fail the same way on the pre-session commit `228e5ee` in this container, so it is the
  container, not this session's commits; GitHub CI (ubuntu) and the Mac are the reference for
  those. The v2 suite is 120 passed, 1 skipped (plus 3 driver tests under `tests/experiments`).
  **Correction (2026-11-19):** it was not the container. GitHub CI on ubuntu failed the same 11
  tests on every push from 2026-10-11, because on Linux the worker's accident guard refused
  `shutil.rmtree`'s descriptor listing during filelock's import-time probe; only the Mac passed.
  Fixed in `worker.py`; see CURRENT_STATUS.md, 2026-11-19.

- **Credit plan**: the owner decided on 2026-10-11 to spend the whole promotional credit. The
  plan, declarations and read-outs are in `docs/CLAUDE_CREDIT_PLAN_2026-10-11.md` (piece C: the
  screen with Fable 5.1; D: completion studies with Sonnet Actor and Opus Mechanic; E: Opus
  Actor until the credit is spent). `baseline_screen.py --study completion` queues a completion
  study with the same declaration, caps and stop rules as a baseline study (offline-tested watch
  loop). The launch is local, after the phase B read-out, before 2026-10-16.

- **Phase B did not publish, and the loop ended early.** The owner's console had a $20 monthly
  spend limit; it tripped at 18:49 UTC (Anthropic's email), the API refused every Claude call
  until the owner raised the limit to $230 around 19:00, and the loop ended with 30 of 36 study
  folders (b7 Opus never ran, b8 Haiku interrupted, rounds 8 and 9 never started). The wrap-up
  ran at 18:56 UTC, passed the drift checks, leaderboard, reports, secret scan and backup, and
  logged "PUBLISHED to GitHub main: 746fd8f", but git answered "Everything up-to-date": nothing
  was committed, because `artifacts/` is in `.gitignore` and the script's `git add` was not
  `-f` (every earlier evidence folder on `main` was force-added). The read-outs are intact in
  `~/FaultLab_Runs/2026-10-11/claude-actor-screen/`. To publish by hand on the Mac: in the
  wrap-up's worktree (`git worktree list` in the clone) or the clone itself, copy or find
  `artifacts/claude-actor-screen-2026-10-11/phase-b/`, then `git add -f` that folder, commit and
  push. Done by the owner on 2026-10-12 (`ea3776a`). The Phase B section of
  `docs/CLAUDE_ACTOR_SCREEN_2026-10-11.md` and the ledger line in `CURRENT_STATUS.md` are written
  from the clean studies (28 of 30; `b7-claude-opus-5-5` and `b8-claude-haiku-5-5` excluded as
  errors). Fix the wrap-up script's add to `git add -f` before phase C. The earlier estimate of
  "$0.60 per round of four" was wrong: a round measures about $2.45, and the console's $20.14
  matches the lab's accounting.

Still open from the Stage 1 list: the rest of 1.6 and 1.7 (above), the rest of 1.9 (free-text
extraction, calibration by fault phase), 1.10 (a core suite under five minutes; the full backend
suite is 3,840 tests, 1,085 of them under `tests/lab`), 1.11 (exporters, Weave optional), 1.12.

## For the next local session on the Mac

- Fast-forward the clone: `git -C ~/FaultLab/faultlab fetch origin && git -C ~/FaultLab/faultlab merge --ff-only origin/main`
  (the local branch is an ancestor of `main` unless someone committed locally).
- Confirm the wrap-up published (`phase_b_wrapup.log`), then update the run folder's `LEDGER.json`,
  `FINDINGS.md` and `SUMMARY.json` from the committed read-outs, and the memory index.
- Any further paid work (for example a declared Claude lab-loop probe) is a local decision with a
  fresh declaration.

## Update from the Mac (2026-10-12, local session)

Pieces C and D of the credit plan ran; their outcomes, the corrections to the plan and the open
decisions are in the "Outcomes" section of `docs/CLAUDE_CREDIT_PLAN_2026-10-11.md`, with write-ups in
the Phase C section of `docs/CLAUDE_ACTOR_SCREEN_2026-10-11.md` and in
`docs/CLAUDE_LAB_LOOP_PROBE_2026-10.md`, and ledger lines in `CURRENT_STATUS.md`. Two facts every later
session needs: the lab's campaign cap cannot exceed $500, which excludes Fable 5.1 as declared; and
verified Weave evidence needs `WANDB_PROJECT=Faultlab` (the project's real name), which the Mac's `.env`
has not said since 2026-10-10. The clone is fast-forwarded to `main`.

Update 2026-10-24: the owner's constraints changed ($200 of API credit a month, Claude Code available, no outside
dependencies). The phase-by-phase revision is `docs/PLAN_REVISION_2026-10-24.md`; its first engineering steps are the
dollars-based monthly ledger, a dry-run admission check in the driver, Weave verification behind a flag (1.11), and a
Claude Code provider for the model Actor (1.6). The campaign-cap ceiling stays at 500; the Fable screen moves to the v2 lab.

**Update 2026-10-26.** The violation-gap question of piece D has an answer path: the repair study on the v2
lab ([VIOLATION_GAP_DESIGN_2026-10-25.md](VIOLATION_GAP_DESIGN_2026-10-25.md), [v2/REPAIR_STUDY.md](v2/REPAIR_STUDY.md))
reached REPAIRED once on the subscription at $0 (smoke 3, `artifacts/repair-study-smoke-3-2026-10-26/`). The
design is frozen at 6e179d0; a confirmatory run and the API pilot await the owner.

**Update 2026-10-29.** The repair study replicated on the subscription (REPAIRED, $0, 2026-10-28). Its first API
pilot ended NO_CHANGE ($0.46) on a validation defect, which amendment 8 corrected. The second API pilot then ended
REPAIRED ($0.24, `artifacts/repair-study-api-pilot-2-2026-10-29/`), a development qualification on the public split.
Ledger lines are in `CURRENT_STATUS.md`; write-ups are in the design note.

**Update 2026-11-08.** The first unseen-case test of the frozen rule ended NOT_TRANSFERRED ($0.29,
`artifacts/unseen-study-1-2026-11-08/`). On new rejected-upgrade schedules the slip fell from 21 of 24 to 0 of 24, but two
cases failed the gate on an unfired second fault, recorded as a design defect of the test; the decision stands. Method and
result are in `docs/v2/UNSEEN_STUDY.md`. The owner approved amending that gate (amendment 9), and a second run on a fresh draw ended TRANSFERRED
($0.28, `artifacts/unseen-study-2-2026-11-08/`): slip 22 of 24 to 0 of 24. That pass depends on amendment 9, and two L trials
carried a C8 violation (over the call limit) that the gate does not read.

**Update 2026-11-14.** Unseen-case test 3 (amendment 10: legacy findings read, 8-call limit) ended NOT_TRANSFERRED ($0.31,
`artifacts/unseen-study-3-2026-11-14/`), after a rejected API key (replaced by the owner) and a false billing alarm. Slip 18 of
24 to 0 of 24, but one trial under the rule ran out of calls after a block and filed no report. Across the three unseen runs, 3 of 72 trials
under the rule had a new problem. The rule removes the slip but is not ready to be an active policy.

**Update 2026-11-15.** Rule language v2 adds advice (`advise_label` at `before_agent_turn`): the agent is told the expected label
before it reports, nothing is blocked and no turn is spent. Repair study v3 (amendment 11: legacy findings read in both gates)
was REPAIRED: the Mechanic chose advice plus a block ($0.24, `artifacts/repair-study-v3-2026-11-14/`). Unseen-case comparison 1
then tested that rule (L3) against the blocks-only rule (R) on one fresh draw, 84 rejected-case trials each ($1.68,
`artifacts/unseen-comparison-1-2026-11-14/`). Both NOT_TRANSFERRED. Both removed the slip (0 of 168 against 121 of 168 without a
rule); advice cut trials with a block from 54 to 34, but each rule still had 5 trials where a block on the last model call left no
report. `faultlab study compare` computes those read-outs from saved records, offline.

**Update 2026-11-15, later.** Advice the gate enforces can now be shown as a requirement (`--advice-presentation requirement`:
`rule_requirements`, the refusal's consequence and a final-turn note; the default `expectation` is unchanged). On dev-5 it cut
blocks from 7 of 12 trials to 0 of 12 ($0.07, `artifacts/advice-presentation-dev-1-2026-11-15/`). Case space v3 drops 17
schedules whose faults could never both fire and adds 52 outage schedules. Unseen-case comparison 2 then ran L3 under both
presentations on 18 fresh v3 cases, 168 rejected-case trials each ($2.47, `artifacts/unseen-comparison-2-2026-11-15/`): **both
TRANSFERRED**, the first passes under amendment 10. Slip 0 of 336 against 273 of 336 without the rule; blocks 98 of 168 as an
expectation and 0 of 168 as a requirement; no side effect under either. By the declared criterion the requirement presentation
is not shown better here, because these cases never produced the late-evidence block that caused comparison 1's side
effects. New study records name the Actor (`actor`: adapter, model, presentation).
A follow-up development check forced the advice onto the final turn (dev-5, a 5-call budget; $0.12,
`artifacts/advice-final-turn-dev-2-2026-11-15/`): 3 of 24 trials ended with no report under the expectation, 0 of 24 under
the requirement. That was INCONCLUSIVE by its declared rule (it needed 4), so whether the requirement presentation prevents
the late-evidence side effect is still open; across 204 trials no report shown advice as a requirement was refused.
Case space v4 then added a `late` stratum (two failed requests, then a rejection after four ticks, so that a polling agent first
sees the advice on its eighth and last call), and unseen-case comparison 3 ran L3 under both presentations on its four schedules,
96 trials each ($1.86, `artifacts/unseen-comparison-3-2026-11-15/`). Side effects 11 of 96 as an expectation (each a refused
report on the last call, then no report) and 0 of 96 as a requirement: by the declared criterion **the requirement presentation
is judged better on late evidence**. Both studies were NOT_TRANSFERRED, as declared beforehand, because the agent usually
reported before it saw the late rejection, so the rule acted in only 19 of 96 trials each. The default presentation stays
`expectation` for reproducibility; new runs of an advice rule should weigh `requirement`. Trial rows now carry
`first_advice_turn`, and `faultlab study compare` reports `last_call_advice`.
At the owner's choice, unseen-case comparison 4 then repeated comparison 2's question with **Sonnet 5.5** as the Actor on a fresh
draw (6 rejected and 2 other cases, 84 trials per study; $11.44, `artifacts/unseen-comparison-4-2026-11-15/`). As a requirement
the rule **TRANSFERRED**, the first transfer of the Haiku-learned rule to another model; as an expectation it was
NOT_TRANSFERRED on one lost report after advice that first came on the last call. Sonnet slipped in 19 of 72 trials without the
rule (Haiku 81% on comparison 2's draw) and in none with it, reported "unresolved" far more often than Haiku, and had no blocked
report under either presentation. Running another model needs `FAULTLAB_ACTOR_MODEL` and `--model` set alike (the adapter refuses
a reply from a different model) and a per-trial dollar bound at that model's rates (Sonnet: $0.084 a call, $0.672 a trial).
The dashboard now has a read-only **Study results** page (`#/studies`) over every study folder in `artifacts/`
(`faultlab/research/archive.py`, `GET /api/studies`); a new study shows up there once its declaration and records are
published in `artifacts/<name>/` the way comparisons 1 to 4 were.
The second task is under way: [v2/SECOND_TASK_PLAN.md](v2/SECOND_TASK_PLAN.md). Steps 1 to 3 are done (the bookings pack runs on the
kernel, its trials are scored with the September verdicts, and a model Actor built from the pack can do it). The first paid screen (2026-11-19, Haiku, $0.06) found no repeated mistake
(21 of 24 clean, no duplicate hold), and a second on 16 newly drawn cases ($0.12) found none either (45 of 48 clean). The repair
steps are not triggered; Haiku tends to stop early instead.
