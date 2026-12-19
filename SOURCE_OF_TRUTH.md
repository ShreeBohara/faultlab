# FaultLab: source of truth

Read this page first, whether you are a person or any AI agent (Claude, ChatGPT/Codex, Gemini, Cursor, Copilot or another).
It wins over every older handoff, status page or prompt in this repository; those stay only as history. Keep it short and
link to details rather than copying them. **Whoever ends a work session updates §2 (snapshot), §4 (short-term plan) and the
change log at the bottom.** If what you see in the repo disagrees with this page, trust what you can verify (code, tests,
git, CI), fix this page, and say so.

## 1. What FaultLab is

FaultLab tests AI agents that take actions.
- It runs an agent on a simulated business task (today an **orders** upgrade and a **booking move**).
- It injects realistic faults: lost answers, errors, slow or expired operations.
- It records every attempt and effect as sealed evidence, and checks the agent's actions and final report against fixed
  rules.
- It then looks for mistakes an agent *repeats*, tries a repair (a rule the agent is given), and tests that repair on fresh
  cases it has never seen.

The October 2026 plan grows this into three products on one engine:
- the **lab**, which proves what an agent actually did;
- the **bench**, which ranks agents;
- **effectsafe**, a runtime library that makes agent actions safe to retry.

The new code (`faultlab/`, `effectsafe/`) grows beside the legacy app (`backend/app`), which keeps every historical store
readable.

## 2. Snapshot (2026-12-19)

- **Works today:**
  - The v2 lab, with two task packs on one world kernel: orders (checks C1–C8) and bookings (checks H1–H8).
  - Adapters: reference, model-actor (orders), pack-actor (any pack), Claude Agent SDK, native and local agents.
  - A belief-versus-effect oracle.
  - Study tools: case draws, screens, repair studies, unseen-case studies, compare.
  - A dashboard with a read-only Study results page.
- **Tests:** about 2,665 offline backend tests (about 22 minutes), 383 frontend unit tests, the production build, and 19
  browser tests. The 203 tests of the September bookings task run separately and are not in CI.
- **CI:** GitHub "Offline checks" was red on `main` from 2026-11-25, because one new test was too strict on Linux. The
  fix was pushed on 2026-12-19 with the owner's OK, together with the repair plan and this page. Check that the latest
  run is green.
- **Latest results:**
  - Bookings screen 3 (Haiku 5.5, 16 newly drawn cases, $0.12) found the first *repeated* mistakes on bookings: hk-s3-5
    failed H3 in 3 of 3 trials, and hk-s3-16 failed H5 in 2 of 3. It also found repeated give-ups on three cases.
  - On orders, repair studies ended REPAIRED on development cases, and unseen-case comparisons showed that rules removed the
    slip.
  - None of this is an active policy.
- **Money:** November's committed Anthropic API spend is **$19.0609** (spend ledger). There is no paid run in progress.
- **Nothing is running:** no paid runs, scheduled jobs, background processes or other agent sessions on this repo (checked
  2026-11-29).

## 3. Phases

| Phase | When | State |
|---|---|---|
| Hackathon build (CoreWeave Hacks, team Gatekeeper) | Sep 12–13 | done |
| Product build on the legacy app: orders task, C1–C8 referee, Actor/Mechanic repair loop, dashboard; phases 1–31 ending in a write-up and demo | Sep | done. The write-up is a saved asset, not the finish line. |
| v2 Stage 0: foundation | Oct | done |
| v2 Stage 1: core (kernel, packs, lab, adapters, CLI, replay, oracle, test triage, exporters, docs) | Oct–Nov | first cuts; the remainder is listed in [docs/v2/README.md](docs/v2/README.md) |
| Research on orders: repair studies and unseen-case studies | Oct 26 – Nov 15 | development qualifications and unseen-case results recorded |
| v2 Stage 2 begins: a second task (bookings) on the same engine | Nov 15–25 | plan steps 1–5 done; screen 3 found repeated mistakes |
| **Now:** bookings repair study 1, UI modernization, the Stage 1 remainder | Dec onward | planned (§4) |

The stages and their budget model are in [docs/PLAN_REVISION_2026-10-24.md](docs/PLAN_REVISION_2026-10-24.md). Stages 2–4 are
packs, adapters and Bench v1; effectsafe 0.1; and the research track. Stages 5–7 are people work rather than compute.

## 4. Short-term plan (next steps, in order)

1. **Confirm GitHub's checks are green** after the 2026-12-19 push. If not, fix that first.
2. **Audit and modernize the UI**, the owner's priority (§6). *Done when:* an audit with measured numbers and an accepted
   design direction exist; the rebuild then goes screen by screen.
3. **Bookings repair study 1, step A.** The plan was accepted on 2026-11-25:
   [docs/v2/BOOKINGS_REPAIR_PLAN.md](docs/v2/BOOKINGS_REPAIR_PLAN.md). Building costs $0. Each paid step (C, then D) needs its own
   money OK from the owner.
4. **Small gaps:**
   - Bookings replay should re-send hold labels, not real ids.
   - An invalid action currently ends the trial.
   - The CLI cannot pass settings to the buggy-bookings adapters.
   - The Study results page should show the give-up decision.
   - The September bookings tests should run in CI; first make the order guard's "newest freeze" selection independent of
     file times.

Steps 2 and 3 can interleave. The agent doing the work decides, and says why.

## 5. Long-term plan

- **The owner's accepted direction** (since September; revise it with evidence):
  1. Complete the core workflow, from connecting an agent and task to discovery, repair and acceptance.
  2. Improve repair quality.
  3. Make it usable by another developer.
  4. Prove reuse beyond the shop (started: bookings).
  5. Make operation dependable: persistence, restarts, isolation, clean setup on another machine.
- **Engine:**
  - Finish Stage 1: a core test suite under five minutes, orders checks moved out of the legacy referee, an HTTP transport,
    exporters with Weave optional, docs v2.
  - Then Stage 2: more packs and fault families, framework adapters, Bench v1.
  - Stage 3: an effectsafe 0.1 release.
  - Stage 4: repairs validated on unseen cases.
- **Product:** the UI becomes the main way people use FaultLab. They connect an agent, see what went wrong and why, try a fix,
  and get evidence they can trust.

## 6. UI direction (owner priority)

**Goal:** clean, fast, efficient and very modern.

**Today:**
- Stack: React 19 + Vite + TypeScript, with hand-written CSS (`frontend/src/styles.css`, about 600 lines) and no component
  library.
- 34 components, many left from the hackathon and research era (sponsor evidence, portability, promotion panels).
- One JavaScript bundle of about 650 KB with no code splitting, plus 33 KB of CSS.
- Light and dark themes.
- 383 unit tests and 19 Playwright browser tests.
- A read-only backend mode for browsing saved evidence.

**Bars to aim for** (measure before you set numbers):
- a small first load with lazy-loaded screens, and instant navigation;
- accessible: keyboard, contrast, screen readers;
- responsive down to phone width;
- one design system (tokens and components);
- consistent loading, empty and error states;
- no provider calls on page load.

**Approach:**
1. Audit first: what each screen is for and who uses it, measured load and bundle numbers, and accessibility findings.
2. Then choose the stack and design system, after comparing current options (component libraries, styling, data fetching,
   charts, design tools) and recording why.
3. Then rebuild screen by screen, keeping the existing tests green.

## 7. How to work here

**Think first.** Treat plans here as proposals.
- Before building, check whether a better way exists *now*: newer tools, libraries, services, repos, papers, or a simpler
  design.
- Write the options and your choice in a short decision note (`docs/ADR_<topic>_<date>.md`).
- Verify assumptions against the code and evidence, and change course when that is justified.
- Prefer the smallest change that proves the point. Verify with tests and by hand.

**Owner rules (non-negotiable):**
- **Secrets:** credentials live only in the root `.env`. Never print, copy or commit them, and never put them in frontend code
  or `VITE_` variables. Never overwrite `.env`; keep `.env.example` blank apart from safe defaults.
- **Publishing:**
  - No GitHub push without the owner's OK, asked each time.
  - After every push, check GitHub's checks once.
  - Before every commit, run a secret scan (`gitleaks git --staged --no-banner --redact .` plus a grep for credential
    patterns) and check its exit code.
  - Never deploy, create or switch remotes, or enable paid overages without the owner.
- **Spending:**
  - No model or provider call unless the owner asked for that run. Startup, page loads, tests and evidence browsing must
    never call a provider.
  - Before a paid run: agree the amount with the owner, then write a declaration (JSON plus sha256) fixed before the run,
    with caps, stop rules and a preflight. Afterwards, add a ledger entry.
  - Plan and usage limits belong to the owner as well.
- **Evidence:**
  - Never open `backend/app/referee/checks.py`, anything under `artifacts/heldout2/`, `audit/promotion.json` or
    `audit/final-audit*.json`, or the sealed case files, trial stores or bundles of unseen draws. Hashing them through the
    gate-freeze script is fine.
  - Never modify saved evidence (`artifacts/`, `~/FaultLab_Runs`); add corrections in new notes.
  - Never weaken the checks (C1–C8, H1–H8), gates or thresholds.
- **Claims:** keep three claims separate: a development qualification, an unseen-case result, and an active policy. A
  correct rejection is not a successful repair.
- **Machine:** use the project `.venv`. Ask before system-wide installs, and never use sudo or change global git settings.
  Only one agent works on this repo at a time.
- **Talking to the owner:** short, simple English. Ask when a choice is genuinely theirs.

## 8. Map

**Code:**
- `faultlab/`, the v2 engine:
  - `core`, `evidence`, `env/kernel`;
  - `packs/orders` and `packs/bookings`;
  - `lab` (store, worker, session, CLI, replay), `adapters`;
  - `referee` (with `oracle`), `research` (study tools), `testing`.
- `effectsafe/`: the runtime library.
- `backend/app/`: the legacy app and API server (studies, providers, spend ledger, native and local agents).
- `frontend/`: the dashboard.
- `taskpacks/`: the September standalone bookings task, whose checks are pinned by sha256.
- `contracts/`, `scripts/`, `docs/` and `docs/v2/`, `artifacts/` (saved evidence; gitignored, so add new evidence with
  `git add -f`).

**Read next:**
- [docs/v2/README.md](docs/v2/README.md): what exists.
- [docs/v2/SECOND_TASK_PLAN.md](docs/v2/SECOND_TASK_PLAN.md).
- [docs/v2/BOOKINGS_REPAIR_PLAN.md](docs/v2/BOOKINGS_REPAIR_PLAN.md).
- [docs/v2/REPAIR_STUDY.md](docs/v2/REPAIR_STUDY.md) and [docs/v2/UNSEEN_STUDY.md](docs/v2/UNSEEN_STUDY.md).
- [CURRENT_STATUS.md](CURRENT_STATUS.md): the detailed dated log, evidence index and spend ledger entries.

**Set up and test:**
- `./scripts/setup.sh` builds the Python 3.12 `.venv` from `backend/requirements.lock` and runs `npm ci` in `frontend/`.
- `./scripts/test.sh backend` runs the backend suite.
- `./scripts/test.sh frontend build browser` runs the frontend tests, the build and the browser tests.
- `.venv/bin/python -m pytest taskpacks/bookings_move_with_hold/tests` runs the September task's tests.
- CI is defined in `.github/workflows/ci.yml`.

**Git:**
- The local branch is `backup/part2-2026-09-22`; it tracks a local backup bundle.
- GitHub is `origin` (`ShreeBohara/faultlab`, public).
- Publish with `git push origin HEAD:main`, only with the owner's OK.

**Only on the owner's Mac:**
- `.env` (credentials);
- `~/FaultLab_Runs` (paid-run folders and trial stores);
- `~/FaultLab_Backups` (bundles);
- the spend ledger, an SQLite file (see [docs/providers.md](docs/providers.md)).

## 9. Lessons to keep

- CI stayed red for five weeks (2026-10-11 to 11-20) because nobody looked after pushing. Check once after every push.
- Every pin in `backend/requirements.txt` must also be in `backend/requirements.lock`; a test now enforces this.
- Linux behaves differently from the Mac: the native worker's guard, and SQLite's `-wal` file. GitHub CI is the Linux
  reference. To reproduce it, use Docker `ubuntu:24.04` with `python3.12-venv` and `python3-minimal`.
- A rule written after seeing the data only describes that data. A decision needs a fresh run, declared beforehand.
- Long agent sessions get expensive per step. Hand off to a fresh session, with this page, rather than letting one grow
  forever.
- If `vite` or `vitest` is missing, `frontend/node_modules` is broken. It was once a link into a deleted folder; run `npm ci`.

## 10. Open decisions for the owner

- Confirm the UI audit as the next big step, or reorder §4.
- Choose when to start bookings repair study 1 (accepted; the plan suggested after the 2026-11-30 usage reset).

## Change log (newest first)

- 2026-12-19: the three pending commits were pushed with the owner's OK; nothing else changed between 11-29 and 12-19.
- 2026-11-29: page created by Claude (Opus 5.5) to hand the project to any agent. It consolidates the old entry points (their
  text is archived in `memory/history/2026-11-29-before-source-of-truth/`) and adds the UI priority.
