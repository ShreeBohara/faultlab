# Tests: what runs where, how long it takes, what to run

Last measured 2026-12-21. Times are GitHub's own (standard Linux runner) unless a line says otherwise.

## What to run

| You want | Command | Time |
|---|---|---|
| A quick check of the backend while you work | `./scripts/test.sh core` | goal: 5 minutes on GitHub, not confirmed yet |
| The tests of what you changed | `cd backend && ../.venv/bin/python -m pytest tests/v2/test_oracle.py` | seconds |
| Everything in the backend, before a merge | `./scripts/test.sh backend` | 27 to 38 minutes |
| The same in pieces | `./scripts/test.sh core slow1 slow2 slow3 slow4 slow5` | the same in one go; a sixth of it per piece |
| The September bookings task's own tests | `./scripts/test.sh bookings` | seconds |
| The tests of four experiment runners, `scripts/tests` | `./scripts/test.sh scripts` | half a minute on a Mac, up to 4 minutes on a very busy one |
| The check that CI runs every piece | `./scripts/test.sh layout` | seconds |
| Frontend tests, build and browser tests | `./scripts/test.sh frontend build browser` | 2 minutes |
| The research experiment tests | `./scripts/test.sh experiments` | 3 minutes |

- Naming a file runs all its tests, slow or not. Changed something under `backend/app/lab`? Run its slow file too.
- A busy laptop is much slower than GitHub: with a load of about 130, a slightly larger core suite took 18 minutes.
- `./scripts/test.sh` without a name still runs backend, frontend, build and browser.

## The CI jobs

Every push and pull request runs all of these at the same time, except the last. A push to `main` always gets its own
complete run; on other branches a newer push stops the older run.

| Job | What it runs | Expected | Limit |
|---|---|---|---|
| Backend tests (core) | every test that is not slow: 1,678 today, about 2,135 with the other 0.1 branches | 3 to 4 min today, perhaps 5 to 7 with those branches | 25 |
| Backend tests (slow1 to slow5), five jobs | 235, 156, 244, 137 and 266 tests | 5 to 8.5 min each | 25 |
| September bookings and experiment script tests | `taskpacks/bookings_move_with_hold/tests`, 208 tests, `scripts/tests`, 184 tests, and `test_suite_layout.py` again | not measured yet; 1 min for the September tests alone | 15 |
| Install check, Linux and macOS | `scripts/check_install.sh` with Python 3.12, 3.13 and 3.14 | not measured yet | 20 |
| v2 offline batch | 6 orders scenarios, twice, scored | 1 min | 15 |
| Frontend, build and browser tests | as named | 3 min | 20 |
| Research experiment tests | 1,343 tests, weekly or by hand | 3.5 min | 60 |

**How the expected times were made.** The new workflow had not run yet. GitHub's log of the old single backend job has a
time for each test file, so each new job is the sum of its files, plus 18 seconds to collect the tests and 41 seconds
to set up. The range covers the fastest and the slowest of four runs (27 and 38 minutes for the old job: runners differ
that much).

| Seconds of tests | core | slow1 | slow2 | slow3 | slow4 | slow5 |
|---|---|---|---|---|---|---|
| Slowest run (50795176162, 2026-12-21) | 167 | 420 | 432 | 418 | 426 | 408 |
| Fastest run (50529728994, 2026-12-19) | 118 | 313 | 300 | 256 | 319 | 303 |

Those runs are older than `test_packaging.py` and `test_suite_layout.py`, which add about 10 seconds to core.

**Five minutes for core is a goal.** The first real run on GitHub has to confirm it, and so does the first one after the other
0.1 branches are merged. The other counts on this page are from this branch alone.

## How a test gets its job

- **A new test needs nothing.** Without a marker it is in core.
- **A slow file** has `pytestmark = pytest.mark.slow(part=N)` below its imports, with N from 1 to 5.
- **No test can fall between the jobs.** `core` is "not slow". Each part leaves out the parts before it, and the last part takes
  every slow test that is left, even one marked with a wrong part or none. `backend/tests/test_suite_layout.py` checks this,
  and that CI runs all six pieces on every push. It also checks that no job but the weekly one has an `if` or a
  `continue-on-error`. It runs in core and in the September job, so dropping either one from CI still turns the other red.

**What is slow:** a whole file that takes over 5 seconds on GitHub, 57 files today. Most run complete campaigns or studies
through the simulator and the scheduler. Three files over the line stay in core because they guard the v2 engine itself:
`v2/test_bookings_pack.py`, `v2/kernel/test_kernel_faults_http.py` and `v2/test_bookings_draw.py`.

**When core grows past five minutes,** mark its slowest files and give them to the part with the least time. To find them:

```bash
gh run view RUN_ID --log | grep "Backend tests (core)" | grep "tests/.*\.py"
```

Each line there is a test file with the time it ended. The slowest files on 2026-12-21, in seconds: `test_heldout_check.py`
243, `test_completion_study.py` 183, `test_completion_evidence_reread.py` 158, `test_diagnosis_rules_loop.py` 142,
`test_planned_agent_execution.py` 141, `test_context_study.py` 119.

## Prices and the calendar

A price in `backend/app/providers/pricing.json` counts for 90 days after it was checked. `scripts/tests/test_runtime_replication.py`
therefore says on which day the table is read, and takes that day from the table. When the settings hold no usable price, the
frozen runners refuse the run if the table's prices are too old, and price it from the table while they are valid.

## Why separate jobs

- **Not parallel tests inside one job (pytest-xdist).** It would be a new package in `backend/requirements.lock`. The hash of that
  file is one of the order task's recorded identities, so it would have to be recorded again. Four processes would also
  compete for one machine, and some tests below measure short times.
- **Not an automatic split** by a plugin or a script. The same new package, or more code to maintain, to save choosing a number.
- **Five slow parts:** the longest file takes 4 minutes and stays whole. More parts would mostly repeat the one-minute start.

## Tests that depend on the speed of the machine

Repaired on 2026-12-21: eight cases of `native_agents/test_native_transport.py` failed on a busy Mac because a 1.5-second limit
ended before the child process had started. They now wait for the child's own failure. Six cases of
`local_agents/test_transport.py` had the same fault with a 1-second limit, and got the same repair.

These still hold a short real-time limit. All passed at a load of about 130, but suspect the machine first if one fails:

- `integration/test_controls.py`, `test_stop_inflight.py`, `test_evidence_projection.py`: a stop must be answered in 0.25 seconds.
- `integration/test_campaign_history.py`, `test_archive_and_read_isolation.py`, `test_run_plan_api.py`: the same within 0.5 seconds.
- `lab/test_convergence.py`: an evidence retry must be queued within 0.1 seconds.
- `telemetry/test_report_deadline.py`: a run must take under 0.1 seconds.
- `simulator/test_faults_http.py`, `v2/kernel/test_kernel_faults_http.py`: a local HTTP client gives up after 1 second.
- `native_agents/test_native_transport.py` (double cancel), `local_agents/test_transport.py` (both cancel tests),
  `integrations/test_agent_contract.py`, `integrations/test_native_adapter_v2.py`, `lab/test_evidence.py`: waits of 2 or 3
  seconds for a start.
- Every test that starts a native or local agent: the product itself allows 1 second for a killed child to end.
