"""The pytest plugin with a user's own agent: scored by default, and a failure that can be read."""
from pathlib import Path
import subprocess
import sys

import pytest

from faultlab.view.names import BOOKINGS, ORDERS

pytest_plugins = ["faultlab.testing.plugin"]

ROOT = Path(__file__).resolve().parents[3]
AGENTS = Path(__file__).parent / "example_agents"
OTHERS = AGENTS / "other_agents.py"


@pytest.mark.parametrize("pack, file, case", [(ORDERS, "orders_agent.py", "dev-5"), (BOOKINGS, "bookings_agent.py", "hk-dev-2")])
def test_a_correct_agent_passes_and_was_really_scored(faultlab_lab, pack, file, case):
    result = faultlab_lab.run(pack, agent=f"{AGENTS / file}:agent", scenarios=[case], model="m", settings={"x": 1})
    result.assert_clean()
    assert result.envelopes[0].outcome.task in ("COMPLETED", "CORRECTLY_REFUSED") and result.envelopes[0].plan.agent.model == "m"
    assert result.envelopes[0].plan.caps.dollars is None and not list(faultlab_lab.root.glob("*.md"))


def test_a_failure_names_each_problem_in_a_sentence_and_says_where_the_story_is(faultlab_lab):
    result = faultlab_lab.run(BOOKINGS, agent=f"{OTHERS}:forgetful", scenarios=["hk-dev-2"])
    with pytest.raises(AssertionError) as failed:
        result.assert_clean()
    text = str(failed.value)
    assert "property H2 violated (DUPLICATE_ACTIVE_HOLDS): It had two holds at the same time" in text
    report = Path(text.split("The whole story: ")[1].splitlines()[0])
    assert report.read_text().startswith("# FaultLab report") and f"The trial store: {result.store_path}" in text


def test_a_function_is_an_agent_too_and_a_crash_is_told(faultlab_lab):
    def agent(task):
        raise ValueError("no idea")
    result = faultlab_lab.run(ORDERS, agent=agent, scenarios=["dev-1"], settings={})
    assert any("the agent's own code raised `ValueError`" in line and "no idea" in line for line in result.problems())


def test_a_passed_limit_fails_the_test(faultlab_lab):
    from faultlab.core import Caps
    for agent, caps, words in (("names_one_cost", {"dollars": 0.01}, "it reported $5.00, and the limit was $0.01"),
                               ("three_calls", {"model_calls": 2}, "It reported 3 model calls, and 2 are allowed")):
        result = faultlab_lab.run(ORDERS, agent=f"{OTHERS}:{agent}", scenarios=["dev-1"], caps=Caps(**{"model_calls": 8, "wall_seconds": 60, **caps}))
        with pytest.raises(AssertionError, match="passed a limit: ") as failed:
            result.assert_clean()
        assert words in str(failed.value)


def test_the_same_judgement_as_the_command_line(faultlab_lab):
    from faultlab.view.reading import read_store
    from faultlab.view.story import tell_batch
    for name in ("gives_up", "hasty", "crashes"):
        result = faultlab_lab.run(ORDERS, agent=f"{OTHERS}:{name}", scenarios=["dev-1", "dev-4"])
        for allowed in (False, True, "dev-1", ["dev-4"], {"dev-1", "dev-4"}):
            story = tell_batch(read_store(result.store_path), allow_unresolved=allowed)
            assert story.clean == (not result.problems(allow_unresolved=allowed)), (name, allowed)


def test_wrong_use_is_refused_in_a_sentence(faultlab_lab):
    for arguments, words in (({}, "Give either"), ({"adapter": "reference-orders", "agent": "a.py:b"}, "Give either"),
                             ({"adapter": "reference-orders", "model": "m"}, "go with agent"), ({"adapter": "reference-orders", "k": 0}, "at least 1")):
        with pytest.raises(ValueError, match=words):
            faultlab_lab.run(ORDERS, **arguments)


def test_loading_the_plugin_imports_nothing_of_the_lab():
    """pytest loads it in every project where FaultLab is installed, also in those that never use it."""
    code = ("import sys, faultlab.testing.plugin\n"
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('faultlab', 'effectsafe', 'taskpacks', 'pydantic', 'fastapi')))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60, check=True)
    assert done.stdout.strip() == "['faultlab', 'faultlab.testing', 'faultlab.testing.plugin']"
