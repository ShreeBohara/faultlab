# v2 pytest plugin

Stage 1, phase 1.7, first cut. `faultlab.testing.plugin` lets a project's own test suite run a
pack's scenarios against an adapter and fail on what the envelopes show. Load it with
`pytest_plugins = ["faultlab.testing.plugin"]` in a conftest or test module (or `-p
faultlab.testing.plugin`).

```python
pytest_plugins = ["faultlab.testing.plugin"]

def test_my_agent_survives_the_orders_faults(faultlab_lab):
    result = faultlab_lab.run("orders.upgrade_then_confirm/v1", "reference-orders", k=2)
    result.assert_clean()
    result.assert_outcomes({"dev-5": "CORRECTLY_REFUSED"})
```

- `faultlab_lab` is a `Lab` bound to the test's temporary directory; each `run` writes its own
  trial store there (`trials-<n>.sqlite3`) so a failing test leaves its evidence behind.
- `Lab.run(pack_id, adapter, scenarios=None, k=1, caps=None, referee=None, name=None, batch_dollars=None)` takes a
  registered adapter id or an adapter object, schedules the scenarios under the caps (defaults:
  8 model calls, 18 HTTP attempts, 20 ticks, 90 seconds, $0) and runs them exactly as
  `faultlab run` does. The referee defaults to the legacy orders checks through the bridge;
  `"none"` leaves the task outcome pending. `caps` bounds one trial. `batch_dollars` caps the whole
  batch and defaults to that bound for every planned trial.
- `RunResult.problems()` lists, per trial, a non-completed execution, a `VIOLATION` task outcome, a
  task left unresolved, every violated property with its note, every false claim or conformance miss
  from the oracle, and every scheduled fault that did not fire. `assert_clean()` fails the test with
  that list; `assert_outcomes({scenario: task})` checks task outcomes per scenario; `by_scenario()`
  groups the envelopes.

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

Offline only. Evidence: `backend/tests/v2/test_pytest_plugin.py` (a clean run passes; an agent that
claims success after one read fails with the violated checks, the false beliefs and the unfired
fault listed; an unscored run is pending and passes only when completion is not required; a batch cut
short by its cap, or one in which nothing ran, never passes; an agent that gives up on a healthy order
fails unless the test allows it; the reference adapters are clean on every built-in scenario).

Not in this cut: markers that declare scenarios on a test, a provider-backed adapter in the
fixture, and the CI action (the repository's own CI runs the offline batch as a smoke job).
