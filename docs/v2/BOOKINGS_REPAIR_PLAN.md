# Bookings repair plan: step 6 of the second task

*2026-11-25. A plan only. Nothing in it is built or run, and writing it cost no API money. It answers step 6 of
[SECOND_TASK_PLAN.md](SECOND_TASK_PLAN.md), which bookings screen 3 triggered.*

## In one paragraph

Screen 3 found the bookings task's first repeated mistakes, and both of its declared decisions make a repair study
worth proposing. Read with screens 1 and 2, the findings are three behaviours, not one: Haiku reports a slow move
PENDING while it still has a turn (H3), stops for good when its first hold expires before the move, and sometimes
reports a move UNKNOWN that it never made (H5). Only the first is within reach of the rule language the orders repair
studies used. This plan proposes **two repair studies, one at a time**. Study 1 targets the premature PENDING report,
with the existing language and one small addition. Study 2, only after study 1 and with the owner's go-ahead, targets
the give-up after an expired hold, which needs a new kind of advice. Each study follows the orders sequence: a fresh
draw declared and sealed before any rule exists, a repair study on development cases, then one unseen test on the
sealed draw. Study 1 should cost about $0.8–1.7 of API money (hard caps $16.26 in all), plus Claude plan usage for the
build and two short Mechanic sessions.

## What the three screens show together

Screen 3's two decisions were declared before it ran; the earlier screens' give-ups are described post hoc. Lined up
by schedule (the case files read only through `bookings_draw.load_cases`), the cases separate three behaviours:

| Behaviour | Cases showing it | Other cases with the same fault |
|---|---|---|
| Reports a slow move PENDING with a turn left, so its hold stays in use (H3) | hk-s3-5: 3 of 3; hk-dev-5: 1 of 3 | hk-s3-7 (also 3 ticks): 0 of 3; 2-tick moves (hk-s3-6, -8): 0 of 6 |
| Stops for good when its first hold expires before the move (a 9-tick cut: it lasts one tick) and never places another | hk-s3-10: 3 of 3; post hoc, with the write-ups: hk-dev-6, hk-new-10, hk-new-12, 3 of 3 each | cuts of 5 or 7 ticks (six cases): 18 of 18 completed |
| After an outage refuses its first `place_hold` call, reports the move UNKNOWN without having moved (H5) | hk-s3-16: 2 of 3 | hk-new-13, hk-s3-15: 6 of 6 completed |

The behaviours overlap with the give-up read-out: all three hk-s3-5 trials and both failing hk-s3-16 trials were also
give-ups. Counting a check failure and a give-up from the same trials as two repeated mistakes would count one
behaviour twice. So each study names one target and reports the other measure beside it.

## Which mistakes to target

**Two studies, one at a time, one target each.**

1. **Study 1: the premature PENDING report.** This is the one most likely to be fixed by a rule the Actor reads. The
   situation shows in the delivered evidence as a condition the language already has (`pending`, about the pack's one
   keyed operation, `move`). The fix asks nothing new of the agent except a corrected report: a report-gate rule can
   read the move's status itself and, when the move has finished, refuse the stale report and say which label the
   evidence now supports. On orders, Haiku corrected every refused report that left it a turn (78 of 78 in unseen
   comparison 1, 98 of 98 in comparison 2). The target is screen 3's declared H1–H8 repeat on hk-s3-5, which is also
   that case's declared give-up repeat, so one study answers both decisions there.
2. **Study 2, later: the give-up after an expired hold.** It is the most repeated behaviour (no trial completed: 0 of
   12 on four cases) and the one a user would mind most. Today's language cannot reach it. The agent must take two new
   actions (place a second hold, then move again), no condition can see a hold (holds are not keyed operations), and no
   step can point at an action. A label rule could only push the agent to claim what it has not done. It needs a new,
   bounded advice step, which the owner decides on after study 1.
3. **No study of its own: UNKNOWN without moving.** A rule could correct the label to NOT_STARTED (as H5 asks) only
   with a new condition, "the move has not started", because no current condition tells a move never tried from one
   whose answer was lost. The corrected report would still be a give-up that H1–H8 accept, and the evidence is two
   trials of one case. hk-s3-16 stays a watched validation case in study 1, and study 2's new condition would make it
   reachable later.

## What a fix would look like

**The format.** A rule in the existing language, proposed by the Mechanic: report-gate steps (`before_final_report`:
read the move's status, wait, require a receipt or a label) and advice (`before_agent_turn`: `advise_label`), on the
alias the bookings pack already declares (`move`: `move_booking` and `get_move_status`, claim `move_outcome`). One shape
the language allows for study 1: when the move's last delivered status is PENDING, wait a few ticks, read the status,
and refuse the report only if the read shows the move finished. That illustrates reach; the study tests whatever the
Mechanic proposes. Two shapes fit badly: a label block while the move is still PENDING (the agent cannot meet it
truthfully) and label advice toward SUCCEEDED (it points at a label the evidence does not yet support). Free-text
advice written by the Mechanic is not recommended. It would edit the agent's prompt in all but name, and the claim
would change from "a runtime rule" to "a hint".

**One addition for study 1: `turn_left`.** The report gate cannot tell whether the agent has a turn left. On orders,
the side effects of blocks came from the turn budget: a report refused on the reserved last turn could not be
corrected (comparisons 1 and 3). On bookings the hazard is sharper, because H3 itself is defined by turns left. A rule
that reads the move on the last turn would likely make a truthful PENDING report stale (H5 asks that PENDING follow
PENDING evidence), and a refusal there would cost the report. A condition `turn_left` (this report is not on the
reserved final turn) lets a rule act only when the agent can still correct its report. The agent is shown its turn
count every turn, so the condition reads nothing the agent cannot see. It would be built, tested and frozen before the
draw, from the orders evidence and H3's wording, not from any bookings rule.

**How the fix is chosen without tuning on its judge.**

- Nobody writes or edits the rule. The Mechanic (Sonnet 5.5 through Claude Code on the owner's subscription, at most
  8 turns, two independent slots) sees one redacted trial of the source case and the rule language, and nothing from
  any later stage.
- It is shown the failed check's id and its public one-line meaning (`table.CHECKS`), never the referee's reasons.
  H3's public meaning states the turn rule, so a success would be a repair from the public contract, not a discovery.
- The unseen draw is declared and sealed before the controls run, so before any rule exists, and its decision rule is
  in that declaration. The case file stays outside the repository. Only counts, the exclusions and its sha256 are
  published, and nothing opens it before the unseen test.
- Every gate, count and read-out is declared before its stage. The code, the rule language and the Mechanic are frozen
  by digest before the controls. There is no rerun after a result, and an amendment applies only to a new draw, with
  the owner's approval.

**What stays fixed.** H1–H8 (`taskpacks/bookings_move_with_hold/checks.py`, sha256 `4b1de555…`; the referee refuses
any other). The give-up rule `bookings-gave-up-early/v1` (module `49c770ff…`), a read-out that never changes a verdict.
The Actor: Haiku 5.5 as `pack-actor`, prompt digest `6a744727…`, no-rule settings digest `66af7ba5…` (a rule changes the
digest, by design). The budgets: 8 model calls, 18 HTTP attempts, 90 seconds, 20 ticks and $0.0336 per trial. The
public pack (`fd9d0a24…`) and the bookings oracle. Amendments 8 and 11: a regression counts only where the rule acted,
and H1–H8 failures count as findings.

## What exists, and what must be built

Most of the orders machinery is reusable plumbing. For bookings it lacks a target that is not an oracle rule id, an
Actor that runs rules, and text and cases supplied by the pack.

| # | Area | Today | Needed for study 1 | Rough size |
|---|---|---|---|---|
| 1 | Actor | `faultlab/adapters/pack_actor.py` (159 lines) runs no rule: no report gate, no advice. | `rule_policy` and `advice_presentation`, wired as in `model_actor.py`; the no-rule digests unchanged and pinned. | 50–80 lines, 6–8 tests |
| 2 | Target | `faultlab/research/repair_study.py` (358) reads the target from the oracle's conformance findings, and the bookings oracle reports none; `ACCEPTABLE` lacks `rejected_or_unresolved` and drawn cases. | A target defined on H1–H8 and report fields (study 1: lowest failed check H3 with `move_outcome` PENDING); bookings outcome classes; drawn cases as source and validation; healthy controls judged on H1–H8. Orders defaults keep their digests. | 60–90 lines, 4 tests |
| 3 | Mechanic | `faultlab/research/mechanic.py` (345): orders task text and `RULE_LANGUAGE`, findings from the oracle. | Task sentence, operations and language supplied by the pack; findings from the failed checks with their public meanings; a new redaction id. Orders prompt and language digests unchanged. | 60–100 lines, 4 tests |
| 4 | Rule language | `effectsafe/rules.py` (200) and `faultlab/lab/rules.py` (260), generic over aliases. | `turn_left` (decision 3). | 30–50 lines, 3 tests |
| 5 | Draw | `faultlab/research/bookings_draw.py` (206): exclusions, case names, the finishable filter. | A target/other split by schedule, printing counts and a digest only. | 30–50 lines, 2 tests |
| 6 | Unseen test | `faultlab/research/unseen_study.py` (312): orders grammar and reference, and a gate that needs the rule to act in 5 of 6 trials. | Bookings cases and reference, and a target-case gate for a rule that acts only when the agent slips (step D). | 120–180 lines, 5 tests |
| 7 | Commands | `faultlab/research/cli.py` (266) builds live arms for `model-actor` and `claude-agent` only. | `pack-actor`, bookings defaults, case files for the repair study. | 40–60 lines |
| 8 | Replay | `faultlab/lab/replay.py` (134) re-sends recorded requests, which hold real hold ids, so the lab refuses a bookings replay. | Re-issue the labels (decision 6). | 30–50 lines, 1 test |
| 9 | Records | `faultlab/research/compare.py` (164) and `archive.py` (497) read orders strata. | Bookings repair and unseen records on the Study results page, named by task. | 40–80 lines |
| 10 | Give-up read-out | `faultlab/research/bookings_give_up.py` (295) classifies sealed envelopes. | Reused as is, per arm. | a small helper |

In all, about 450–750 lines of library code and 600–900 lines of tests, plus each stage's declaration and launcher
scripts, modelled on screen 3's. Study 2 would add an advice step that names an action, a condition about a move that
has not started or was refused before acceptance (80–120 lines across effectsafe and the lab, with tests), a target on
the give-up class, and its own Mechanic text.

**Added on 2026-12-22 (the accepted text above is unchanged): the journal must be fixed first.** On bookings, the lab's journal
keeps a write as `UNKNOWN` after `SUCCEEDED`, `FAILED` or `PENDING`, and after a hold was placed or released, because
`TrialSession._deliver` does not look under `data`, where bookings replies carry these fields. The rule conditions read the
journal: a rule for a pending move would never act, and `require_receipt` would refuse a correct success. So study 1 waits for
this fix, which is made in a chat of its own ([release note, §6](../ADR_RELEASE_0_1_2026-12-21.md)). Step A also needs a test
that the conditions hold on real bookings replies. No bookings rule has run yet, and the verdicts of the three screens are not
affected.

## The fair test sequence (study 1)

Every paid step needs the owner's OK and a declaration first. Its launcher stops before any call if the declaration,
a script or the ledger is not the declared one, as screen 3's did.

**Step A: build and dry run ($0).** Items 1–10, then the whole repair study and unseen test offline through the worker
on development cases, with a scripted model and a scripted Mechanic, labelled a plumbing check and never repair
evidence. Exit: the new tests and the full backend suite pass; the orders pack, checker, prompt, policy and Mechanic
digests and pack-actor's no-rule digests are unchanged; screen 3's draw still reproduces; a manual check and a short
write-up.

**Step B: declare and seal the unseen draw ($0, before any rule exists).** The space is the bookings grammar without the
8 public cases and the 32 of screens 2 and 3 (518 candidates left). Seed text
`<commit>|fd9d0a24…|bookings-repair-1:unseen`, fixed in the declaration. Two strata: **target**, schedules whose move
succeeds after 3 or 5 ticks and whose first hold is not cut to expire before the move (47 candidates before the filter,
22 of them with 3 ticks), 12 cases; and **other**, every other schedule, 4 cases. A case is kept only if the September
reference completes it in 3 of 3 runs ($0). The declaration also fixes step D's decision rule. Exit: the declaration
with the case file's sha256, the file outside the repository, and nothing else read.

**Step C: the repair study, a development qualification.** A 3-trial preflight on hk-dev-1 first.

- Controls: 6 trials of the source case **hk-s3-5** and 3 of the healthy case **hk-dev-1**, with no rule. The gate
  opens if at least 3 of the 6 carry the target and at least 2 healthy controls are valid with no H1–H8 failure.
- Mechanic: up to two slots, each shown the first control that carries the target.
- Candidate: 6 trials without the rule (B0) and 6 under it (L) on hk-s3-5. It qualifies if every L trial is valid and
  carries neither the target nor any H1–H8 failure nor a false belief, L completes at least as often as B0, and the rule
  acted at least once.
- Validation: the 8 public cases and the 15 other screen-3 cases, 3 trials per arm, judged only where the rule acted.
  Where it acted, these must also complete: hk-dev-1, -2, -3, -5, -8 and the 13 screen-3 cases Haiku completed there.
- Decision: REPAIRED at the first slot that passes validation; NO_CHANGE if the gate stays shut or no slot passes;
  INCOMPLETE if a stage could not run.

Claim: REPAIRED is a development qualification on development cases, not an unseen-case result. NO_CHANGE means the
lab worked and turned every proposal down; a correct rejection is not a successful repair. Stop rules: a shut gate
ends the study after the controls (about $0.03–0.04 with the preflight); no unseen test runs without REPAIRED; an
INCOMPLETE stage is reported and not rerun without the owner's OK. An unused sealed draw stays sealed for the next
declared study, since it was fixed before any rule existed.

**Step D: the unseen test, only after REPAIRED.** The frozen rule (its digest declared) on the sealed draw: 6 trials per
arm in each target case and 3 per arm in each other case, after a 3-trial preflight on hk-dev-1 under the rule.

- A target case passes if every L trial completed its execution, every L trial where the rule acted delivered a report
  with no H1–H8 failure and no false belief, and those trials complete at least as often, as a rate, as the B0 trials
  that completed. Unlike the orders gate, it does not ask the rule to act in 5 of 6 trials: this rule acts only when the
  agent proposes a report while the move is pending, which is the slip itself.
- An other case passes the validation rule: inert if the rule never acted, otherwise every trial where it acted is
  clean and completes.
- NOT_TRANSFERRED if any case failed. INCONCLUSIVE if none failed but the target appeared in fewer than 6 B0 trials of
  the target cases, or the rule acted in fewer than 6 L trials, since then little was tested. TRANSFERRED otherwise.
  INCOMPLETE if a stage could not run.
- Declared read-outs, as description: the target by arm (with Fisher's p), the rule's acts and refusals, side effects
  (the rule acted and the trial has a failure or no report), give-up classes by arm, H1–H8 counts, false beliefs and
  model calls.

Claim: TRANSFERRED is an unseen-case result for this frozen rule, with Haiku 5.5, on new schedules of this one task. It
is not an active policy, and says nothing about other tasks or models. Stop rules: one run per draw, with no rerun and
no change to the rule, the cases or the gate after a result.

**Step E: write-up ($0).** Ledger entries in CURRENT_STATUS.md, this file, and the records on the Study results page.

**Study 2, if approved after study 1.** The same steps. Its build adds the advice step (one of the pack's tool names in
a fixed sentence, shown when a move was refused before acceptance), designed from the public hk-dev-6 only and frozen
before its own sealed draw (target: a first hold cut to expire before the move, 26 candidates before the filter), which
also leaves out study 1's draw. Its source is hk-s3-10 or hk-dev-6 (both 3 of 3). H2 (a second hold while the first is
still active) is the obvious new harm to watch, and the gates already count it.

## Costs

The basis: Haiku 5.5 costs $0.1/$0.5 per MTok, and screens 1–3 cost $0.0024–0.0026 a trial (screen 3: $0.1151 for 48).
A rule may add a call or an observation, so $0.0025–0.0035 a trial is used here. The bound is $0.0336 a trial (8 calls
at $0.0042). Every batch is capped at its trials' bound, a study refuses to start if its maximum bound exceeds its
declared cap, and for each run the process monthly cap is lowered to that month's committed dollars plus the run's cap.

| Step | Trials | Expected API money | Hard cap |
|---|---|---|---|
| A and B: build, dry run, draw | none paid | $0 | $0 |
| C: preflight | 3 | about $0.01 | $0.11 |
| C: repair study, if the gate shuts | 9 | $0.02–0.03 | within the study cap |
| C: repair study, one slot reaching validation | 159 | $0.40–0.56 | within the study cap |
| C: repair study, both slots in full | 309 | $0.77–1.08 | $10.39 |
| C: the Mechanic, two sessions on the subscription | none | $0 billed (orders: $0.02–0.04 API-equivalent a study) | 8 turns a session |
| D: preflight and unseen test | 3 + 168 | $0.43–0.60 | $5.76 |
| **Study 1 in all** | up to 483 | **about $0.84–1.70** | **$16.26** |

Study 2 would cost about the same: $0.7–1.5 expected, with hard caps of about $14.6 (its unseen test has 8 target cases
and 4 others). Both studies together: about $1.6–3.2 expected, with hard caps of about $31.

**Plan usage (the owner's Claude subscription), rough guesses to agree before each part:** step A 12–20% of a weekly
meter, step B 2–4%, step C 4–6% (a Mechanic proposal took 2–3 turns and 6,500–14,000 input tokens on orders), step D
3–5%, step E 1–2%, and study 2's build another 8–12%. The meter is read between parts, work stops at the agreed line,
and no part is scheduled into a fresh plan limit without asking.

## Decisions for the owner

1. **Targets and order.** Recommended: study 1 on the premature PENDING report (hk-s3-5); study 2 on the give-up after an
   expired hold only after study 1; no study of its own for hk-s3-16's UNKNOWN label.
2. **The fix's format.** Recommended: a rule in the existing format, proposed by the Mechanic (report gate and label
   advice on the `move` alias), not free-text advice.
3. **`turn_left`.** Recommended: add it in step A and freeze it, so a rule can act only when the agent can still correct
   its report. The alternative is the language as it is, which leaves the last-turn hazard for the study to find.
4. **Advice presentation.** Recommended: `requirement` for study 1's runs, recorded in pack-actor's settings digest. On
   orders no report shown advice this way was refused (262 trials, two Actors), and lost reports after advice first
   shown on the last call were 0 of 32, against 15 of 31 as an expectation. The default stays `expectation`.
5. **Source and validation.** Recommended: source hk-s3-5 (development evidence; hk-dev-5's 1 of 3 would likely keep the
   gate shut), healthy hk-dev-1, and validation on the 8 public cases and the 15 other screen-3 cases.
6. **Replay.** Recommended: fix the bookings replay in step A, so the study's bundles can be replayed. The alternative
   is to declare the gap.
7. **The draw and its gate.** Recommended: 12 target and 4 other cases, sealed in step B before the controls, with step
   D's gate (no "acts in 5 of 6" term; at least 6 slips without the rule and 6 acts under it).
8. **Money.** Recommended: a go-ahead per paid step, as quoted: step C within $10.50 with its preflight, step D within
   $5.76.
9. **Study 2's new step.** Recommended: decide after study 1's result, not now.

**Settled 2026-11-25:** the owner accepted all nine recommendations. Building waits for the 2026-11-30 plan reset,
in a fresh chat (this one carried too much history to be cheap).

## Risks and known gaps

- **One spare turn.** H3 and the give-up rule both count one non-reserved turn as budget left. A trial that needed two
  or three more turns (place a hold, move, poll) can count as a give-up although one turn could not have finished it;
  hk-s3-10's give-ups had one or two spare turns. The read-outs keep spare turns visible.
- **H3 and give-up overlap.** All three hk-s3-5 trials were both, and so were both failing hk-s3-16 trials. One study
  has one target; the other measure is reported, never claimed as a second repair.
- **Small numbers.** Study 1 rests mostly on one case, chosen because it failed 3 of 3, so fresh controls may show less
  and the gate may stay shut. On the fresh draw the slip may be too rare: it appeared in 4 of 9 trials on 3-tick moves,
  three of them on hk-s3-5. That would make the test INCONCLUSIVE. Twelve target cases lower the risk but do not remove
  it, and 5-tick schedules may mostly fail the reference filter (it must finish with a turn to spare).
- **Haiku variance.** At 3–6 trials per arm the rates are coarse. Amendment 8's lesson stands: judge regressions only
  where the rule acted.
- **The rule's own read is delivered evidence.** The referee's input includes observations a rule made, so a rule that
  reads the move and then lets a PENDING report through would likely turn an H3 into an H5 (to be confirmed by a
  scripted test in step A). Only a rule that refuses the stale report is safe, and the agent needs a turn left to
  correct it.
- **A correction touches several fields.** After a finished move the report must change the move, the slot, the open
  holds and `overall` together. A block names only the label it requires, so a partial correction would fail H5 or show
  a false belief.
- **New harm on rejected moves.** A rule that polls a pending move on hk-dev-4 or hk-dev-7 may meet a rejection with the
  hold still open and one turn left, which could turn an honest unresolved report into an H3. Validation is there to
  catch this where the rule acted.
- **H8's limits.** A rule's waits and steps count against the wait (4) and policy-step (32) limits.
- **A guard, not a habit.** A rule that polls for the agent repairs the outcome, not Haiku's habit, and the write-ups
  must say so.
- **Replay.** Until item 8 is done, a bookings bundle replays the real hold ids, and the lab refuses them.
- **New code in the Actor.** A bug in pack-actor's rule wiring would touch both arms. The pinned no-rule digests and
  the dry run guard against it.
- **A sealed draw is unread, not secret.** Its seed text is published, so anyone could regenerate it. The guard is that
  nobody does before the unseen test.

## Starting study 1 (after the 2026-11-30 plan reset)

Open a fresh chat in this folder and give it this:

> Continue FaultLab. Read CLAUDE.md, CURRENT_STATUS.md and docs/v2/BOOKINGS_REPAIR_PLAN.md. The owner accepted all nine
> recommendations on 2026-11-25. Build step A of study 1 ($0, no provider calls) with its tests, run the full offline
> backend suite, and stop before any paid step to ask the owner for that step's money go-ahead. Check GitHub's checks once
> after every push.
