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

## 2. Snapshot (2026-12-22)

- **Works today:**
  - The v2 lab, with two task packs on one world kernel: orders (checks C1–C8) and bookings (checks H1–H8).
  - Six adapters:
    - `reference-orders` and `reference-bookings` (correct scripted agents), and `buggy-bookings`;
    - `model-actor` (a model on orders);
    - `pack-actor` (a model on any pack that declares an actor brief; today only bookings);
    - `claude-agent` (Claude Code through its SDK).
  - **Your own agent:** one Python function runs on both tasks (`faultlab.agents.load_agent`), from Python only. Wrong tool
    calls, invalid reports and unmeasured costs are recorded as such. These results cannot be compared with the study
    results: the agent gets another task text, and a wrong call does not end its trial.
  - **Install:** FaultLab builds as two packages, `faultlab` 0.1.0.dev0 and `effectsafe` 0.1.0a0, and both tasks are scored
    from an install. Both are alpha and **not published**.
  - **Safety:** a model without a usable price is refused before any call ([rules](docs/providers.md)). A batch that skipped a
    planned trial never passes as clean: `faultlab run` exits 3, and 130 on Ctrl-C.
  - A belief-versus-effect oracle.
  - Study tools: case draws, screens, repair studies, unseen-case studies, compare.
  - A dashboard with a read-only Study results page.
  - Native and local agents run only in the legacy app (`backend/app`), not in the v2 lab.
- **Not yet:** a command and a report for your own agent, a guide, and a published package. Until then `faultlab run` scores
  only when you name a referee, and exits 0 even when a trial broke a rule or was not scored.
- **Where the code is:** the fixes and release packages 1, 2, 4 and 6 are merged in the local branch (§8). GitHub does not have
  them yet.
  - The last commit of package 2 is `4203b24` on `claude/own-agent-a97e0b`.
- **Tests and CI:**
  - The new workflow runs the backend suite as a core job and five slow jobs. It also runs the September bookings tests, the
    tests in `scripts/tests`, and install checks on Linux and macOS with Python 3.12 to 3.14.
  - **It ran on GitHub for the first time on 2026-12-22**, on a test branch with all branches of the first wave together, before
    the last commits of packages 2 and 4. Everything on Linux passed: 3,382 backend tests (9 skipped), 208 bookings tests, 184
    script tests, 383 frontend tests, the build, 19 browser tests, and the install check with Python 3.12, 3.13 and 3.14.
  - The longest job took about 7 minutes; before, the backend alone took 38. The core job runs tests for about 5.6 minutes, so the
    target of five is not reached yet.
  - The install check on GitHub's Mac machines has not run yet, because none was free. On the owner's Mac it passed with 3.12 and 3.13.
  - GitHub was last green on 2026-12-21, at `0689c4c`, with the old workflow: backend 2,667 passed and 9 skipped; frontend 383
    unit tests, the build and 19 browser tests; research 1,110 passed and 233 skipped.
- **Results on orders:**
  - *Development:* four repair studies ended REPAIRED and three NO_CHANGE.
  - *Unseen cases:* 4 of 11 records are TRANSFERRED ([docs/v2/UNSEEN_STUDY.md](docs/v2/UNSEEN_STUDY.md)).
  - On the rejected cases of those 11 records, the wrong label appeared in 512 of 840 trials without the rule and in 0 of
    840 with it. **The zero is by construction:** the rule blocks a report that carries that label.
  - The better sign is correct refusals: from 125 to 634 of 840. The rest did not become correct: with the rule, 179 trials
    still reported the upgrade unresolved, 25 ended with no report, and 2 broke C8 by using nine model calls, one over its
    limit, after the rule blocked a report (195, 8 and 0 without it).
  - Nine records used Haiku 5.5 and two Sonnet 5.5, all on this one task and one kind of mistake. Nothing shows a wider effect.
- **Results on bookings:** screen 3 (Haiku 5.5, 16 newly drawn cases, $0.12) found the first *repeated* mistakes: hk-s3-5
  failed H3 in 3 of 3 trials, and hk-s3-16 failed H5 in 2 of 3. It also found repeated give-ups on three cases. No repair
  has been tried.
- **There is no active policy.**
- **Money:** no API spend is recorded for December so far. November's committed Anthropic API spend is **$19.0609** (spend
  ledger). There is no paid run in progress.
- **Next:** the push to GitHub, then release packages 3 and 5 (§4).

## 3. Phases

| Phase | When | State |
|---|---|---|
| Hackathon build (CoreWeave Hacks, team Gatekeeper) | Sep 12–13 | done |
| Product build on the legacy app: orders task, C1–C8 referee, Actor/Mechanic repair loop, dashboard; phases 1–31 ending in a write-up and demo | Sep | done. The write-up is a saved asset, not the finish line. |
| v2 Stage 0: foundation | Oct | done |
| v2 Stage 1: core (kernel, packs, lab, adapters, CLI, replay, oracle, test triage, exporters, docs) | Oct–Nov | first cuts; the remainder is listed in [docs/v2/README.md](docs/v2/README.md) |
| Research on orders: repair studies and unseen-case studies | Oct 26 – Nov 15 | development qualifications and unseen-case results recorded |
| v2 Stage 2 begins: a second task (bookings) on the same engine | Nov 15–25 | plan steps 1–5 done; screen 3 found repeated mistakes |
| **Now:** safety and honesty fixes, then release 0.1; the dashboard rebuild beside it | Dec onward | fixes and four of the eight release packages done, apart from a short list; not on GitHub yet (§4) |

The stages and their budget model are in [docs/PLAN_REVISION_2026-10-24.md](docs/PLAN_REVISION_2026-10-24.md). Stages 2–4 are
packs, adapters and Bench v1; effectsafe 0.1; and the research track. Stages 5–7 are people work rather than compute.

## 4. Short-term plan (next steps, in order)

The owner chose "fixes, then release" on 2026-12-21.

1. **Put the fixes on GitHub.** They are merged locally. *Done when:* `main` is pushed with the owner's OK and GitHub's checks are
   green, including the first run of the new workflow.
2. **Release 0.1:** another developer installs the engine and tests their own agent. The plan, its eight packages and what is
   left of each are in [the release note](docs/ADR_RELEASE_0_1_2026-12-21.md#7-work-packages). It needs no model spend.
   - Done, apart from the list there: installable (1), bring your agent (2), `effectsafe` repairs (4), fast checks (6).
   - Next, at the same time, because they own different files: honest fingerprints (3), and run and report (5).
     Beside them, in its own chat: the bookings journal defect (below).
   - Then the guide (7), then the release (8).
3. **Beside step 2: rebuild the dashboard on the new engine** (§6), starting with the audit. The audit has started, on a branch
   whose name begins with `claude/ui-audit`.
4. **A small paid test: does explaining the label in the instructions work as well as the repair rule?** Proposed. It
   needs the owner's money approval first.
5. **Bookings repair study 1** ([plan](docs/v2/BOOKINGS_REPAIR_PLAN.md), accepted 2026-11-25) waits for the result of step 4
   and for the fix of the bookings journal (step 2). Each paid step needs its own OK. Steps 4 and 5 also need a fresh price check first (§10).

**Known defects outside the release** (the release note says which ones block 0.1):
- *Before the next paid study:*
  - on bookings, the lab's journal keeps a write as `UNKNOWN` after a clear answer, so repair rules and the Mechanic get a wrong
    picture. Verdicts, the oracle and all orders results are not affected. This one is also fixed before 0.1 (step 2);
  - a stopped batch cannot be resumed; its trials stay `READY`;
  - a cancelled `claude-code:` model call leaves its program running;
  - JSON `true` as a price is read as $1 per million tokens;
  - the Mechanic has no dollar limit of its own;
  - a comment in `.env.example` names the wrong place for the spend ledger (it is `~/.faultlab/spend-ledger.sqlite3`).
- *Later:* the bench leaderboard shows 0 of 64 false beliefs for bookings while the records hold 13; replaying a healthy
  bookings run diverges; the Study results page does not show the give-up decision; the command line cannot pick a buggy
  bookings agent by name.

## 5. Long-term plan

- **The owner's accepted direction** (since September; revise it with evidence):
  1. Complete the core workflow, from connecting an agent and task to discovery, repair and acceptance.
  2. Improve repair quality.
  3. Make it usable by another developer.
  4. Prove reuse beyond the shop (started: bookings).
  5. Make operation dependable: persistence, restarts, isolation, clean setup on another machine.
- **Engine:**
  - Finish Stage 1: bring the core tests under five minutes on GitHub (about 5.6 now), orders checks moved out of the legacy referee, an HTTP transport,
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
- **Several chats at once:** one writer per area, each in its own worktree and branch, changing only the files its brief
  names. The main chat plans, writes the briefs, checks the results, and merges after the owner's approval.
- **Checking a package:** somebody who did not write it tries to break it. A false record or verdict, money spent unseen, or
  existing work that breaks stops the merge. Everything else goes on the list for the release.
- **Talking to the owner:** short, simple English. Ask when a choice is genuinely theirs.

## 8. Map

**Code:**
- `faultlab/`, the v2 engine:
  - `core`, `evidence`, `env/kernel`;
  - `packs/orders` and `packs/bookings`;
  - `lab` (store, worker, session, CLI, replay), `adapters`, `agents` (your own agent);
  - `referee` (with `oracle`), `research` (study tools), `testing`.
- `effectsafe/`: the runtime library.
- `backend/app/`: the legacy app and API server (studies, providers, spend ledger, native and local agents).
- `frontend/`: the dashboard.
- `taskpacks/`: the September standalone bookings task, whose checks are pinned by sha256.
- `pyproject.toml`, `effectsafe/pyproject.toml`, `packaging/`: the two packages ([how to build](packaging/README.md)).
- `contracts/`, `scripts/`, `docs/` and `docs/v2/`, `artifacts/` (saved evidence; gitignored, so add new evidence with
  `git add -f`).

**Read next:**
- [docs/v2/README.md](docs/v2/README.md): what exists.
- [docs/v2/SECOND_TASK_PLAN.md](docs/v2/SECOND_TASK_PLAN.md).
- [docs/v2/BOOKINGS_REPAIR_PLAN.md](docs/v2/BOOKINGS_REPAIR_PLAN.md).
- [docs/v2/REPAIR_STUDY.md](docs/v2/REPAIR_STUDY.md) and [docs/v2/UNSEEN_STUDY.md](docs/v2/UNSEEN_STUDY.md).
- [docs/ADR_RELEASE_0_1_2026-12-21.md](docs/ADR_RELEASE_0_1_2026-12-21.md): the plan for release 0.1.
- [CURRENT_STATUS.md](CURRENT_STATUS.md): the detailed dated log, evidence index and spend ledger entries.

**Set up and test:**
- `./scripts/setup.sh` builds the Python 3.12 `.venv` from `backend/requirements.lock` and runs `npm ci` in `frontend/`.
- `./scripts/test.sh <stage>` runs one piece, for example `core` (the quick backend tests), `backend`, `bookings`, `scripts`, or
  `frontend build browser`. All stages and times are in [docs/v2/TEST_TRIAGE.md](docs/v2/TEST_TRIAGE.md).
- `./scripts/check_install.sh` builds both packages from a clean commit and scores both tasks from an install.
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
- The bash 3.2 of macOS can end with 0 when an unset variable stops a script that has an EXIT trap. Such a script needs a
  "finished" mark on its last line, as in `scripts/check_install.sh`.
- If `vite` or `vitest` is missing, `frontend/node_modules` is broken. It was once a link into a deleted folder; run `npm ci`.

## 10. Open decisions for the owner

- For release 0.1 ([§9 of the release note](docs/ADR_RELEASE_0_1_2026-12-21.md#9-decisions-only-the-owner-can-make)): create the
  PyPI and TestPyPI accounts, and name the two newcomers.
- An external drive for a second copy of the evidence backup. The copy of 2026-12-21 is on the same disk as the originals.
- The amount for the small "explain the label" test (§4, step 4).
- **Prices.** A paid run needs a price that was checked in the last 90 days. The DeepSeek prices can be used up to and including
  2026-12-29, the Claude prices up to and including 2027-01-08. Llama 3.3 70B (too old) and the OpenAI gpt-5 family (never
  verified) have no usable price today. Who checks them before the next paid run?

## Change log (newest first)

- 2026-12-22: the new workflow ran on GitHub for the first time, on a test branch; everything on Linux passed. The dashboard audit
  started.
- 2026-12-22: all branches of the first wave merged locally: the price check, honest runs, and release packages 1, 2, 4 and 6.
  Added the price dates, the defects to fix before the next paid study (one of them new: the bookings journal), and how a package
  is checked.
- 2026-12-21: the owner accepted the plan for 0.1 with both tasks. The names `faultlab` and `effectsafe` are not taken on PyPI.
  Release packages 1 and 4 started.
- 2026-12-21: the owner chose "fixes, then release". Added the plan for 0.1; corrected the adapter list and the unseen-case
  results; replaced "one agent at a time" with one writer per area.
- 2026-12-19: the three pending commits were pushed with the owner's OK; nothing else changed between 11-29 and 12-19.
- 2026-11-29: page created by Claude (Opus 5.5) to hand the project to any agent. It consolidates the old entry points (their
  text is archived in `memory/history/2026-11-29-before-source-of-truth/`) and adds the UI priority.
