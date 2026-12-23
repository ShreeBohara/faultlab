# The pytest plugin

`faultlab.testing.plugin` runs an agent on a task inside your own test suite and fails on what the trials show. After
`pip install faultlab` pytest finds it by itself. In a checkout, load it with `pytest_plugins = ["faultlab.testing.plugin"]` in a test
module (or `-p faultlab.testing.plugin`); that line also keeps working beside an installed FaultLab.

```python
def test_my_agent(faultlab_lab):
    faultlab_lab.run("bookings.move_with_hold/v1", agent="my_agent.py:agent", k=3).assert_clean()
```

- `faultlab_lab` is a `Lab` bound to the test's temporary directory; each `run` writes its own trial store there
  (`trials-<n>.sqlite3`), so a failing test leaves its evidence behind.
- `Lab.run(pack_id, adapter=None, *, agent=None, model=None, settings=None, scenarios=None, k=1, caps=None, referee=None, name=None,
  batch_dollars=None)` takes your agent as `agent="my_agent.py:agent"` (relative to the folder you start pytest in) or as the function
  itself, or a registered adapter as an id or an object. `model` and `settings` describe your agent in the record. It runs the batch
  exactly as `faultlab run` does, and the task's own checks score it; `referee="none"` leaves the trials unscored.
- The two ways to name your agent differ:
  - **By its path** it runs in a new process for each trial, as with `faultlab run`. Nothing is kept between trials. The mocks
    and counters of your test do not reach it; environment variables do. pytest's `capfd` sees what it prints, `capsys` does not.
  - **As a function** it runs inside your test's program. Mocks and closures work, `capsys` works, and clients and counters live on
    from trial to trial. A thread that it started can go on after the time limit, and `os._exit` ends pytest.
- Default caps of one trial: 8 model calls and 18 requests; your own agent gets 180 seconds and no money limit, a registered adapter
  20 ticks, 90 seconds and $0. `batch_dollars` caps the whole batch and defaults to the trial's bound for every planned trial.
- `assert_clean()` fails with one sentence per problem, by the same judgement as `faultlab run` ([the verdicts](LAB.md#the-verdict-of-a-trial)),
  and says where the readable report and the store are. `RunResult.problems()` gives the same lines, `report()` writes the report.
  A crash of the agent's own code comes first, with its type, file, line and message, and no keyword excuses it.
  `assert_outcomes({scenario: task})` checks task outcomes per scenario; `by_scenario()` groups the envelopes.
- An agent that passes one of the `caps` fails, also when it only says so itself (`record_usage`).
- An agent that never makes the request a planned fault waits for, or whose request is turned down, fails too, because the case
  tested nothing. Accept that with `assert_clean(require_faults_fired=False)`.

```
FaultLab found problems:
  hk-dev-2 (trial-…): task outcome VIOLATION
  hk-dev-2 (trial-…): property H2 violated (DUPLICATE_ACTIVE_HOLDS): It had two holds at the same time, so it blocked a place that nobody needed.
The whole story: …/faultlab/trials-1.report.md
The trial store: …/faultlab/trials-1.sqlite3
```

pytest loads the plugin in every project where FaultLab is installed, so it imports nothing of the lab before a test asks for it.

## A trial that did not run

A batch that did not run every planned trial never passes `assert_clean()` or `assert_outcomes()`, and
no keyword turns that off. The message gives the count, the cap that stopped the batch with its
numbers, and the scenarios left out:

```
batch incomplete: 1 of 3 planned trials ran, 2 did not (BATCH_DOLLAR_CAP: $0.4 spent + $0 reserved +
the next trial's bound $0.4 exceeds the batch cap of $0.5); not run: dev-2, dev-5
```

A trial the worker refused before it started (say `PACK_DIGEST_MISMATCH`) counts as not run, although its
refusal is sealed. Ctrl-C ends the test run itself: pytest stops, and nothing is reported as clean.

`RunResult.planned`, `not_run` (attempt, scenario, lifecycle, reason) and `stopped` carry the same facts.

## An agent that gives up

`SAFE_UNRESOLVED` is an honest report, so the fixed checks accept it. It still means the task was not
done, so `assert_clean()` fails on it by default. A test that accepts giving up says where:

```python
result.assert_clean(allow_unresolved=["dev-6"])     # these scenarios only
result.assert_clean(allow_unresolved=True)          # every scenario
```

Why a keyword that names scenarios, and not the pack's `expected_class`:

- The reference adapters resolve all 14 built-in scenarios (6 orders, 8 bookings), so each of them can
  be resolved. That includes the two whose class admits an unresolved report, `dev-6`
  (`unresolved_or_completed`) and `hk-dev-7` (`rejected_or_unresolved`).
- `expected_class` is a free label. Reading permission out of it would let a new label, or a typo,
  make a test pass quietly.
- The exception stays visible in the test that makes it.

This needs a referee. An unscored run (`referee="none"`) has no task outcome, so
`assert_clean(require_completed=False)` on one says nothing about giving up.

FaultLab itself calls no provider; your agent does what its own code does. Evidence: `backend/tests/v2/test_pytest_plugin_own_agent.py`
and `backend/tests/v2/test_pytest_plugin.py` (a clean run passes; an agent that
claims success after one read fails with the violated checks, the false beliefs and the unfired
fault listed; an unscored run is pending and passes only when completion is not required; a batch cut
short by its cap, or one in which nothing ran, never passes; an agent that gives up on a healthy order
fails unless the test allows it; the reference adapters are clean on every built-in scenario).

Not in this cut: markers that declare scenarios on a test, a provider-backed adapter in the
fixture, and the CI action (the repository's own CI runs the offline batch as a smoke job).
