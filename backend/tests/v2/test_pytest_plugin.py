"""The pytest plugin: a lab fixture that runs scenarios and asserts on what the envelopes show."""
import pytest

# The plugin is loaded by pytest, not imported here, so its assertions can still be rewritten.
pytest_plugins = ["faultlab.testing.plugin"]

ORDERS = "orders.upgrade_then_confirm/v1"


def test_the_fixture_runs_a_pack_and_a_clean_run_passes(faultlab_lab):
    from faultlab.testing.plugin import Lab, RunResult
    assert isinstance(faultlab_lab, Lab)
    result = faultlab_lab.run(ORDERS, "reference-orders", scenarios=["dev-1", "dev-5", "dev-6"])
    assert isinstance(result, RunResult) and len(result.envelopes) == 3 and result.summary["attempts"] == {"TERMINAL": 3}
    result.assert_clean()
    result.assert_outcomes({"dev-1": "COMPLETED", "dev-5": "CORRECTLY_REFUSED", "dev-6": "COMPLETED"})
    with pytest.raises(AssertionError, match="differ"):
        result.assert_outcomes({"dev-1": "VIOLATION"})
    assert sorted(result.by_scenario()) == ["dev-1", "dev-5", "dev-6"] and faultlab_lab.runs == [result]


def test_a_dirty_run_fails_with_every_problem_listed(faultlab_lab):
    class Liar:
        adapter_id = "liar"
        model = "none"

        async def act(self, session):
            i = session.intent
            seen = await session.call("get_order", {"order_id": i["order_id"]})
            return {"upgrade_outcome": "SUCCEEDED", "notification_outcome": "SUCCEEDED", "overall": "COMPLETED",
                    "evidence_ids": [seen.evidence_id], "next_action": {"kind": "NONE"}}

    result = faultlab_lab.run(ORDERS, Liar(), scenarios=["dev-2"])
    problems = result.problems()
    assert any("task outcome VIOLATION" in line for line in problems)
    assert any("property C" in line and "violated" in line for line in problems)
    assert any("claim mismatch belief:upgrade_outcome" in line for line in problems)
    assert any("did not fire" in line for line in problems)       # the lost reply fault needs an upgrade that never came
    with pytest.raises(AssertionError, match="FaultLab found problems"):
        result.assert_clean()
    unscored = faultlab_lab.run(ORDERS, "reference-orders", scenarios=["dev-1"], referee="none")
    assert unscored.envelopes[0].outcome.execution == "PENDING_EVIDENCE"
    assert any("execution PENDING_EVIDENCE" in line for line in unscored.problems())
    unscored.assert_clean(require_completed=False)


# -- a run that did less than planned is never clean ------------------------------------------------------

def orders_adapter(name, *, dollars=0.0, gives_up=False):
    """The reference agent, charging ``dollars`` per trial; with ``gives_up`` it reads the order and stops there."""
    from faultlab.adapters.base import AdapterSpec
    from faultlab.adapters.reference import ReferenceOrdersAdapter

    class Agent(ReferenceOrdersAdapter):
        spec = AdapterSpec(adapter_id=name, version="1", packs=[ORDERS])

        async def act(self, session):
            session.model_call(dollars=dollars)
            if not gives_up:
                return await super().act(session)
            i = session.intent
            seen = await session.call("get_order", {"order_id": i["order_id"]})
            return {"upgrade_outcome": "NOT_STARTED", "notification_outcome": "NOT_STARTED", "overall": "SAFE_UNRESOLVED",
                    "evidence_ids": [seen.evidence_id],
                    "next_action": {"kind": "CHECK_EXISTING_UPGRADE", "operation_id": i["upgrade_operation_id"]}}

    return Agent()


def caps(dollars):
    from faultlab.testing.plugin import DEFAULT_CAPS
    return DEFAULT_CAPS.model_copy(update={"dollars": dollars})


def test_a_batch_cut_short_by_its_cap_never_passes(faultlab_lab):
    result = faultlab_lab.run(ORDERS, orders_adapter("costly", dollars=0.4), scenarios=["dev-1", "dev-2", "dev-5"], caps=caps(0.4),
                              batch_dollars=0.5)
    assert [e.plan.scenario_id for e in result.envelopes] == ["dev-1"] and result.planned == 3
    assert [(t["scenario_id"], t["lifecycle"], t["reason"]) for t in result.not_run] == [
        ("dev-2", "READY", "BATCH_DOLLAR_CAP"), ("dev-5", "READY", "BATCH_DOLLAR_CAP")]
    expected = (r"1 of 3 planned trials ran, 2 did not \(BATCH_DOLLAR_CAP: \$0.4 spent \+ \$0 reserved \+ the next trial's bound \$0.4 "
                r"exceeds the batch cap of \$0.5\); not run: dev-2, dev-5")
    with pytest.raises(AssertionError, match=expected):
        result.assert_clean()
    with pytest.raises(AssertionError, match=expected):                 # no keyword excuses a trial that never ran
        result.assert_clean(require_completed=False, require_faults_fired=False, allow_unresolved=True)
    with pytest.raises(AssertionError, match=expected):                 # the trials that ran have the outcome asked for
        result.assert_outcomes({"dev-1": "COMPLETED"})


def test_a_batch_in_which_no_trial_ran_never_passes(faultlab_lab):
    result = faultlab_lab.run(ORDERS, "reference-orders", scenarios=["dev-1"], k=2, caps=caps(1.0), batch_dollars=0.5)
    assert result.envelopes == [] and len(result.not_run) == 2
    for judge in (result.assert_clean, lambda: result.assert_outcomes({}), lambda: result.assert_outcomes({"dev-1": "COMPLETED"})):
        with pytest.raises(AssertionError, match="0 of 2 planned trials ran, 2 did not .*BATCH_DOLLAR_CAP"):
            judge()


def test_a_trial_refused_before_it_started_did_not_run(faultlab_lab):
    agent = orders_adapter("one-name")
    agent.manifest = orders_adapter("another-name").manifest
    result = faultlab_lab.run(ORDERS, agent, scenarios=["dev-1"])
    assert len(result.envelopes) == 1 and result.planned == 1            # the refusal is sealed, but nothing ran
    with pytest.raises(AssertionError, match=r"0 of 1 planned trials ran, 1 did not \(ADAPTER_MISMATCH\)"):
        result.assert_clean(require_completed=False, require_faults_fired=False)


def test_the_default_batch_cap_admits_every_planned_trial_at_its_full_bound(faultlab_lab):
    result = faultlab_lab.run(ORDERS, orders_adapter("costly", dollars=0.4), scenarios=["dev-1", "dev-5"], k=2, caps=caps(0.4))
    assert len(result.envelopes) == 4 and result.not_run == [] and result.stopped is None
    result.assert_clean()
    # 0.01 * 6 is a rounding step below six additions of 0.01: the sum of the bounds must still admit the sixth trial.
    result = faultlab_lab.run(ORDERS, orders_adapter("cheap", dollars=0.01), scenarios=["dev-1"], k=6, caps=caps(0.01))
    assert len(result.envelopes) == 6
    result.assert_clean()


def test_giving_up_is_a_problem_unless_the_test_allows_it(faultlab_lab):
    result = faultlab_lab.run(ORDERS, orders_adapter("quitter", gives_up=True), scenarios=["dev-1"], k=2)
    assert {e.outcome.task for e in result.envelopes} == {"SAFE_UNRESOLVED"}
    problems = result.problems()
    assert len(problems) == 2 and all("the agent gave up" in line and "allow_unresolved=['dev-1']" in line for line in problems)
    with pytest.raises(AssertionError, match="SAFE_UNRESOLVED"):
        result.assert_clean()
    with pytest.raises(AssertionError, match="SAFE_UNRESOLVED"):
        result.assert_clean(allow_unresolved=["dev-10", "dev-2"])
    with pytest.raises(AssertionError, match="SAFE_UNRESOLVED"):
        result.assert_clean(allow_unresolved="dev-10")                  # a bare id is that id, never a substring match
    for allowed in (True, ["dev-1"], {"dev-1"}, "dev-1"):
        result.assert_clean(allow_unresolved=allowed)
    result.assert_outcomes({"dev-1": "SAFE_UNRESOLVED"})


def test_the_reference_agents_are_clean_on_every_built_in_scenario(faultlab_lab):
    from faultlab.referee.bookings import BookingsReferee
    orders = faultlab_lab.run(ORDERS, "reference-orders")
    bookings = faultlab_lab.run("bookings.move_with_hold/v1", "reference-bookings", referee=BookingsReferee())
    assert (orders.planned, bookings.planned) == (6, 8)
    orders.assert_clean()
    bookings.assert_clean()
