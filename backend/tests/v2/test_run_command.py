"""``faultlab run`` says what did not run: the trials, the reason and the exit code."""
import json

import pytest

from faultlab import __main__ as cli
from faultlab.adapters import registry
from faultlab.adapters.base import AdapterSpec
from faultlab.adapters.reference import PACK_ID, ReferenceOrdersAdapter
from faultlab.lab import TrialStore


class CostlyAdapter(ReferenceOrdersAdapter):
    """The reference agent, charging $0.40 per trial."""
    spec = AdapterSpec(adapter_id="costly-orders", version="1", packs=[PACK_ID])

    async def act(self, session):
        session.model_call(dollars=0.4)
        return await super().act(session)


@pytest.fixture
def run(tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(registry.ADAPTERS, "costly-orders", (__name__, "CostlyAdapter"))

    def run(*argv):
        code = cli.main(["run", "--store", str(tmp_path / "trials.sqlite3"), "--pack", PACK_ID, "--adapter", "costly-orders",
                         "--referee", "legacy", "--json", "--scenario", "dev-1", "--scenario", "dev-5", "--dollars", "0.4", *argv])
        out, err = capsys.readouterr()
        return code, json.loads(out), err
    return run


def test_a_batch_stopped_by_its_cap_lists_what_did_not_run_and_exits_3(run, tmp_path):
    code, summary, err = run("--k", "2", "--batch-dollars", "0.9", "--bundle", str(tmp_path / "batch.zip"))
    assert code == 3
    assert summary["planned"] == 4 and [t["scenario_id"] for t in summary["trials"]] == ["dev-1", "dev-5"]
    assert [(t["scenario_id"], t["lifecycle"], t["reason"]) for t in summary["not_run"]] == [
        ("dev-1", "READY", "BATCH_DOLLAR_CAP"), ("dev-5", "READY", "BATCH_DOLLAR_CAP")]
    assert summary["stopped"]["reason"] == "BATCH_DOLLAR_CAP" and "$0.8 spent" in summary["stopped"]["detail"]
    assert err.count("\n") == 1 and "2 of 4 trials ran, 2 did not (BATCH_DOLLAR_CAP: " in err
    with TrialStore(tmp_path / "trials.sqlite3") as store:                    # the ids listed are the store's own
        ready = [a.attempt_id for a in store.attempts(batch_id=summary["batch_id"], lifecycle="READY")]
    assert ready == [t["attempt_id"] for t in summary["not_run"]] and summary["bundle"]["path"] == str(tmp_path / "batch.zip")


def test_a_batch_in_which_nothing_ran_exits_3(run):
    code, summary, err = run("--batch-dollars", "0.1")
    assert code == 3 and summary["trials"] == [] and len(summary["not_run"]) == 2 and "0 of 2 trials ran" in err


def test_a_batch_that_ran_every_trial_exits_0_and_says_so(run):
    code, summary, err = run("--k", "2")
    assert code == 0 and err == ""
    assert summary["planned"] == len(summary["trials"]) == 4 and summary["not_run"] == [] and summary["stopped"] is None
