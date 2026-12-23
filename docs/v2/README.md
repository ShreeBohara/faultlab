# FaultLab v2: what exists so far

The plan (October 2026) rebuilds FaultLab into three products on one engine: the **lab** that
proves what an acting agent actually did, the **bench** that ranks agents on it, and
**effectsafe**, the runtime layer that enforces it. The rebuild is a strangler refactor: new
packages beside the legacy `backend/app`, which stays importable and keeps every historical
store readable. This page lists the pieces that exist, each with its evidence.

| Piece | Where | Doc | Evidence |
|---|---|---|---|
| Core vocabulary (canonical JSON, digests, ids, caps) | `faultlab/core` | `EVIDENCE.md` | identity byte-identical to the legacy lab (tests) |
| Trial envelope and the legacy projection | `faultlab/evidence` | `EVIDENCE.md` | 6,667 of 6,667 archived episodes project |
| World kernel and the orders pack | `faultlab/env/kernel`, `faultlab/packs/orders` | `KERNEL.md` | the 20 simulator tests pass against it; a foreign pack runs on it |
| Task-pack interface, registry and `packs` command | `faultlab/packs` | `PACKS.md` | orders parity with the legacy manifest, hooks, tools, report schema and checker digest (tests) |
| Typed trial store, scheduler, worker, session, kernel transport | `faultlab/lab` | `LAB.md` | all six orders scenarios run to sealed envelopes on the kernel through effectsafe; a batch that skipped a planned trial is never clean (tests) |
| Legacy orders referee behind the v2 `Referee` protocol | `faultlab/referee/legacy.py` | `LAB.md` | C1 to C8 pass on every scenario for the scripted agent; a false success claim is a violation (tests) |
| Adapter interface, the deterministic reference adapter, registry, `run` command | `faultlab/adapters`, `faultlab/lab/cli.py` | `ADAPTERS.md` | the reference adapter passes C1 to C8 on every scenario; `faultlab run` to sealed envelopes (tests) |
| Model Actor adapter: the legacy prompt loop on the session, comparable with the screens | `faultlab/adapters/model_actor.py` | `ADAPTERS.md` | a scripted model passes C1 to C8 with decoded citations; invalid answers, retries and losses behave as the legacy Actor (tests) |
| pytest plugin and the CI smoke job | `faultlab/testing/plugin.py`, `.github/workflows/ci.yml` | `TESTING.md` | a clean run passes, a lying agent fails with every problem listed (tests); CI runs the offline batch |
| Test pieces and CI jobs: a core suite, five slow parts, September bookings, `scripts/tests`, install checks | `scripts/test.sh`, `.github/workflows/ci.yml` | `TEST_TRIAGE.md` | a test checks that no backend test falls between the pieces; the new workflow ran on GitHub on 2026-12-22 and passed on Linux; its Mac install check has not run yet |
| Replay: recorded inputs in a fresh world, divergence stop, cut points | `faultlab/lab/replay.py` | `EVIDENCE.md` | a replay reproduces the recorded run; a different world stops at the first divergence (tests) |
| Belief-versus-effect oracle v1 | `faultlab/referee/oracle` | `ORACLE.md` | 144 of 144 agreement with recorded C5/C6 on the Claude screen |
| effectsafe 0.1 alpha | `effectsafe/` | `EFFECTSAFE.md` | the non-idempotent create, same-bytes resend and no-decay tests; tests for long operations, declared success words, expired keys, failed writes and threads |
| Your own agent: one Python function on both tasks, from Python only | `faultlab/agents` | [release plan](../ADR_RELEASE_0_1_2026-12-21.md) | plain functions match the built-in agents on all 14 cases, and faulty ones are caught (tests) |
| Two installable packages, alpha, not published | `pyproject.toml`, `effectsafe/pyproject.toml`, `packaging/` | [packaging](../../packaging/README.md) | `scripts/check_install.sh` scores both tasks from the wheels; passed on a Mac with Python 3.12 and 3.13 |
| Providers beyond W&B, verified prices, monthly ledger | `backend/app/providers` | `../providers.md` | live smoke and the four-model screen |
| First multi-provider data | runs folder | `../CLAUDE_ACTOR_SCREEN_2026-10-11.md` | 72 live episodes, four models |
| Study archive and the dashboard's Study results page | `faultlab/research/archive.py`, `backend/app/studies.py`, `frontend/src/components/StudiesScreen.tsx` | `UNSEEN_STUDY.md` | every committed study reads with its declaration verified; sealed files are never served (tests) |
| Second task: the bookings pack | `faultlab/packs/bookings`, `faultlab/referee/bookings.py`, `faultlab/adapters/september_bookings.py` | `SECOND_TASK_PLAN.md`, `PACKS.md` | steps 1–5 done: the kernel world answers every September request alike, and 216 trials through the worker get the September verdicts (tests). Three paid screens with Haiku 5.5: screens 1 ($0.06) and 2 ($0.12) found no repeated mistake; screen 3 ($0.12, 16 newly drawn cases) found the first ones, `hk-s3-5` failing H3 in 3 of 3 trials and `hk-s3-16` failing H5 in 2 of 3, and repeated give-ups on three cases. Step 6, a repair study, is planned and not run (`BOOKINGS_REPAIR_PLAN.md`) |
| Pack Actor adapter: a model Actor built from a pack's own brief | `faultlab/adapters/pack_actor.py` | `ADAPTERS.md` | drives any pack that declares an actor brief, today only bookings (tests; the three bookings screens) |
| Claude agent adapter: Claude Code through its SDK, on orders | `faultlab/adapters/claude_agent.py` | `ADAPTERS.md` | tests with a scripted harness in place of the SDK; one declared live run (`artifacts/claude-agent-adapter-smoke-2026-10-25/`) |
| Repair studies on orders (development cases) | `faultlab/research` | `REPAIR_STUDY.md` | seven committed records: four REPAIRED, three NO_CHANGE |
| Unseen-case studies and comparisons on orders | `faultlab/research` | `UNSEEN_STUDY.md` | 11 committed records: 4 TRANSFERRED, 7 NOT_TRANSFERRED. No rule is an active policy |

Tests for the new packages live in `backend/tests/v2`. `./scripts/test.sh core` runs all but four slow files of
them, `./scripts/test.sh backend` runs them all (`TEST_TRIAGE.md`).

## Run it offline

No provider, no key: the deterministic reference adapter on the kernel-hosted orders world, scored
by the fixed checks through the bridge, then the bench board over the bundle.

```bash
./scripts/setup.sh --backend-only
./.venv/bin/python -m faultlab packs                       # the registered packs and their digests
./.venv/bin/python -m faultlab run --store /tmp/fl/trials.sqlite3 --pack orders.upgrade_then_confirm/v1 \
    --adapter reference-orders --referee legacy --k 3 --bundle /tmp/fl/batch.zip
./.venv/bin/python -m faultlab store /tmp/fl/trials.sqlite3
./.venv/bin/python -m bench.harness.leaderboard /tmp/fl --markdown /tmp/fl/leaderboard.md
```

Inside a test suite, the same run is `faultlab_lab.run(...)` plus `assert_clean()` (`TESTING.md`).
The research track's first study runs the same way: `faultlab study repair --adapter reference-orders
--mechanic none ...` offline (the gate stays closed: the reference agent never slips), or with the live
adapters, a rule policy and the Claude Code Mechanic (`REPAIR_STUDY.md`).

## Not there yet

**For the first release (0.1):** a command for your own agent, scoring by default, a readable report,
fingerprints that cover all code, a guide, and the published packages. The plan is [ADR_RELEASE_0_1_2026-12-21.md](../ADR_RELEASE_0_1_2026-12-21.md).

**The rest of Stage 1:**

- The orders checks still live in the legacy backend (the rest of 1.3); an install carries exact copies. The pack pins their digest, and a run without a
  referee leaves the task outcome pending.
- An HTTP transport for the worker (the rest of 1.5).
- The native and local agents (the rest of 1.6). They exist only in the legacy app. The model-backed adapters exist
  (`model-actor`, `pack-actor`, `claude-agent`), but they need the legacy backend's settings and prices.
- The rest of the CLI and a reusable CI action (1.7).
- The rest of the oracle: free-text extraction and calibration.
- The rest of test triage: the core suite takes about 5.6 minutes on GitHub; the target is under five.
- Exporters with Weave optional (1.11), and docs v2 (1.12).

**Known defects** are listed, with what blocks 0.1, in section 6 of the release plan. The legacy loop still runs the older
research path on `backend/app`.
