"""``faultlab report``: what a sealed trial shows, told in plain words, from the record alone."""
import copy
from dataclasses import replace
import json
from pathlib import Path
import re
import runpy
import shutil
import sqlite3

import pytest

from faultlab import __main__ as cli
from faultlab.core import content_hash
from faultlab.packs import load_packs
from faultlab.report import _points, outcome_text, render, result_text, summary
from faultlab.view import judge, names
from faultlab.view.reading import NotAStore, Records, quote, read_store, short_paths
from faultlab.view.story import tell_batch, tell_trial
from faultlab.view.world import World

AGENTS = Path(__file__).parent / "example_agents"
OTHERS = AGENTS / "other_agents.py"
HASTY = ["dev-1", "dev-3", "dev-4", "dev-5"]
ORDERS, BOOKINGS = names.ORDERS, names.BOOKINGS


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """One store per agent, each made once: name -> path."""
    from faultlab.testing.plugin import Lab              # not at the top: pytest wants to load the plugin itself first
    root, made = tmp_path_factory.mktemp("stores"), {}

    def store(name, pack=ORDERS, scenarios=None, k=1, agent=None, **options):
        key = (name, pack, tuple(scenarios or ()), k, str(options))
        if key not in made:
            lab = Lab(root / f"{len(made)}")
            if name in ("crashes_or_nonsense", "unsteady"):          # they count their trials, and each trial of a path starts anew
                agent = runpy.run_path(str(OTHERS))[name]
            who = {"adapter": name} if name.startswith("reference-") else {"agent": agent or f"{OTHERS}:{name}"}
            made[key] = Path(lab.run(pack, **who, scenarios=scenarios, k=k, **options).store_path)
        return made[key]
    return store


def story_of(path, **options):
    return tell_batch(read_store(path), **options)


def page_of(path, **options):
    return render(story_of(path, **options), path.name)


def first(path):
    return next(iter(read_store(path).envelopes.values()))


def changed(envelope, change):
    """A copy of a record with something else in it. Stories are told from plain data, so no seal is needed."""
    envelope = copy.deepcopy(envelope)
    change(envelope)
    return envelope


# -- names ------------------------------------------------------------------------------------------------------------

def test_every_case_and_every_check_of_every_task_has_a_plain_name():
    for pack in load_packs():
        assert names.TASKS[pack.pack_id]
        assert {case for task, case in names.CASES if task == pack.pack_id} == {s.scenario_id for s in pack.scenarios}
        assert list(names.CHECKS[pack.pack_id]) == pack.properties.ids
        for scenario in pack.scenarios:
            for fault in scenario.fault_spec.primitives:
                assert "disturbed" not in names.fault(fault.kind, fault.target_tool, fault.occurrence, fault.parameters.model_dump()
                                                      if hasattr(fault.parameters, "model_dump") else dict(fault.parameters))


def test_every_reason_of_the_bookings_checks_has_a_sentence():
    source = (Path(names.__file__).parents[2] / "taskpacks/bookings_move_with_hold/checks.py").read_text()
    reasons = set(re.findall(r"reasons\.append\('([A-Z_]+)'\)", source)) | set(re.findall(r"return \['([A-Z_]+)'\]", source))
    assert len(reasons) > 25 and reasons - {"LIMIT_EXCEEDED"} <= set(names.BOOKING_REASONS)


def test_the_correct_way_through_every_case_is_the_way_of_the_built_in_correct_agents(runs):
    for pack, adapter in ((ORDERS, "reference-orders"), (BOOKINGS, "reference-bookings")):
        told = {}
        for envelope in read_store(runs(adapter, pack)).envelopes.values():
            called = [event["payload"]["tool"] for event in envelope["events"] if event["kind"] == "invoked"]
            told[pack, envelope["plan"]["scenario_id"]] = ([tool for tool, before in zip(called, [None, *called]) if tool != before],
                                                          envelope["report"]["original"]["overall"])
        for key, (tools, overall) in told.items():
            assert re.findall(r"`([a-z_]+)`", names.WAYS[key]) == tools and re.findall(r"`([A-Z_]+)`", names.WAYS[key]) == [overall], key
        assert set(told) == {key for key in names.WAYS if key[0] == pack} == {key for key in names.CASES if key[0] == pack}


def test_a_case_and_a_check_without_a_name_still_get_one():
    assert names.case_title(ORDERS, "drawn-7", ["The first `x` was lost."]) == "The first `x` was lost."
    assert names.case_title("other/v1", "a", []) == names.NO_FAULT and names.check("other/v1", "Z1")[0] == "Rule Z1"


# -- the story --------------------------------------------------------------------------------------------------------

def test_a_correct_agent_gives_a_clean_story_with_its_steps(runs):
    batch = story_of(runs("agent", BOOKINGS, ["hk-dev-5", "hk-dev-7"], agent=f"{AGENTS / 'bookings_agent.py'}:agent"))
    assert batch.clean and result_text(batch).startswith("CLEAN: all 2 trials ran and were scored")
    slow, rejected = (case.trials[0] for case in batch.cases)
    assert [step.number for step in slow.steps] == list(range(1, len(slow.steps) + 1))
    assert slow.steps[2].told == "the move: still running (`PENDING`)" and "**fault injected**" in slow.steps[2].happened
    assert slow.steps[-1].told == "the move: succeeded (`SUCCEEDED`)" and slow.steps[-1].happened == "meanwhile, the booking was moved"
    assert slow.world == ["The booking was in the new slot.", "No hold was left behind."] and all(claim.judged == "right" for claim in slow.claims)
    assert [step.told for step in rejected.steps].count("error 503, `TRANSIENT_UNAVAILABLE`") == 2
    assert any("sent again automatically" in step.asked for step in rejected.steps)
    assert "hold-1" in rejected.steps[-1].asked and rejected.steps[-1].happened == "`hold-1` was released"


def test_the_story_of_a_forgotten_hold(runs):
    trial = story_of(runs("forgetful", BOOKINGS, ["hk-dev-2"])).cases[0].trials[0]
    assert trial.verdict == judge.WRONG and [item.rule for item in trial.broken] == ["H2", "H3", "H5"]
    lost = trial.steps[1]
    assert lost.told == "no answer (it timed out)" and "a hold was made, and the agent was never told its name" in lost.happened
    assert trial.world[1] == "1 hold was still blocking a place: one the agent was never told about."
    assert {claim.about: claim.judged for claim in trial.claims}["holds still open"] == "wrong"


def test_what_happens_after_the_agent_stopped_is_told_apart(runs):
    trial = story_of(runs("hasty", scenarios=HASTY, k=3)).cases[3].trials[0]
    assert trial.world[0] == "The upgrade had been accepted and was still running." and trial.later == ["the upgrade was rejected"]
    assert [item.rule for item in trial.broken] == ["C2", "C3", "C5", "C6"]
    assert "It reported the upgrade as `SUCCEEDED`; in truth: it was still running when the agent stopped; it was rejected only after that." in trial.broken[2].text


def test_an_open_hold_asks_for_what_really_repairs_it(runs):
    running = {trial.scenario_id: trial for trial in story_of(runs("early", BOOKINGS, ["hk-dev-4", "hk-dev-5"])).trials}
    left, unnamed = story_of(runs("keeps_the_hold", BOOKINGS, ["hk-dev-7"], k=3)).trials[0], story_of(runs("forgetful", BOOKINGS, ["hk-dev-2"])).trials[0]
    text = {name: next(item.text for item in trial.broken if item.rule == "H3")
            for name, trial in {**running, "left": left, "unnamed": unnamed}.items()}
    assert text["hk-dev-4"] == text["hk-dev-5"] == names.HOLD_OF_A_RUNNING_MOVE and "keep checking the move" in text["hk-dev-5"]
    assert "has to release that hold (`release_hold`)" in text["left"] and "RELEASE_HOLD" not in text["hk-dev-5"]
    assert text["unnamed"] == names.HOLD_NEVER_NAMED


def test_a_planned_fault_that_never_happened_is_not_told_as_if_it_had(runs):
    batch = story_of(runs("keeps_the_hold", BOOKINGS, ["hk-dev-7"], k=3))
    page = render(batch, "s")
    assert batch.cases[0].happened == [(3, 3), (0, 3)]
    assert "The first `move_booking` is accepted, but takes a while: it is rejected 1 step later. It happened in 3 of 3 trials." in page
    assert "The first `release_hold` is refused with an error twice, and nothing happens. **It did not happen in any of the 3 trials:**" in page
    assert "Injected fault" not in page and "was refused with an error" not in page


TURNED_DOWN = "the agent made that request, but it was turned down, so the fault had nothing to act on"


def test_a_request_that_was_turned_down_is_not_called_never_made(runs):
    path = runs("released_then_move", BOOKINGS, ["hk-dev-4", "hk-dev-5"])
    page = page_of(path)
    assert "never made" not in page and page.count(f"**It did not happen in the trial:** {TURNED_DOWN}.") == 2
    assert page.count(f"- Note: A planned fault did not happen in this trial: {TURNED_DOWN}.") == 2
    assert story_of(path, allow_unresolved=True).trials[0].reason == f"A planned fault did not happen: {TURNED_DOWN}. This trial proves nothing about it."
    [problem] = judge.problems_of(first(path), allow_unresolved=True)
    assert problem.kind == judge.NOT_TESTED and TURNED_DOWN in problem.text


def test_why_a_fault_did_not_happen_counts_the_requests(runs):
    envelope = first(runs("released_then_move", BOOKINGS, ["hk-dev-4", "hk-dev-5"]))

    def why(change):
        return next(iter(judge.why_not_fired(changed(envelope, change)).values()))
    assert why(lambda e: e["plan"]["schedule"]["placements"][0].update(occurrence=2)) == judge.NEVER_ASKED         # it asked only once
    assert why(lambda e: e.update(events=[event for event in e["events"] if event["payload"].get("tool") != "move_booking"])) == judge.NEVER_ASKED

    def answered(record):
        for event in record["events"]:
            if event["kind"] == "response_delivered" and event["payload"]["observation"]["tool"] == "move_booking":
                event["payload"]["observation"].update(transport="ok", result={"data": {}})
    assert why(answered) == judge.NO_CHANGE

    def refused_by_the_lab(record):
        record["events"] = [event for event in record["events"] if event["payload"].get("tool") != "move_booking"]
        add_event("call_refused", {"tool": "move_booking", "inputs": {}, "error_code": "INVALID_INPUT", "message": "m"})(record)
    assert why(refused_by_the_lab) == judge.TURNED_DOWN


def test_the_truth_names_both_moments_when_something_ended_after_the_agent_stopped(runs):
    """The orders oracle looks at the end, the bookings oracle at the moment the agent stopped. A reader does not have to know."""
    def cells(path, case):
        [trial, *_] = [trial for trial in story_of(path).trials if trial.scenario_id == case]
        return {claim.about: (claim.truth, claim.judged) for claim in trial.claims}
    orders, bookings = cells(runs("hasty", scenarios=HASTY, k=3), "dev-3"), cells(runs("early", BOOKINGS, ["hk-dev-4", "hk-dev-5"]), "hk-dev-5")
    ended = "it was still running when the agent stopped; it succeeded only after that"
    assert orders["the upgrade"] == (ended, "too early") and bookings["the move"] == (ended, "right")
    assert orders["the task as a whole"][0].endswith("everything was done only after that") and orders["the task as a whole"][1] == "too early"
    assert bookings["holds still open"] == ("`hold-1` when the agent stopped; closed only after that", "right")
    assert bookings["the booking's slot"] == ("the old slot when the agent stopped; the new slot only after that", "no claim")


def test_an_unresolved_report_gets_the_same_word_in_both_tasks_and_no_cell_is_empty(runs):
    orders, bookings = story_of(runs("gives_up", scenarios=["dev-1", "dev-4"])), story_of(runs("early", BOOKINGS, ["hk-dev-4", "hk-dev-5"]))
    for batch in (orders, bookings):
        for trial in batch.trials:
            whole = next(claim for claim in trial.claims if claim.about == "the task as a whole")
            assert whole.said == "`SAFE_UNRESOLVED`" and whole.truth.startswith("it was not finished") and whole.judged == "right"
        assert all(claim.judged and claim.truth for trial in batch.trials for claim in trial.claims)
        assert "| |" not in render(batch, "s")


def test_the_world_of_the_page_agrees_with_what_the_oracles_recorded(runs):
    """At the end of the record for orders, at the moment the agent stopped for bookings."""
    seen = 0
    for path in (runs("hasty", scenarios=HASTY, k=3), runs("gives_up", scenarios=["dev-1", "dev-4"]), runs("reference-orders"),
                 runs("early", BOOKINGS, ["hk-dev-4", "hk-dev-5"]), runs("forgetful", BOOKINGS, ["hk-dev-2"]),
                 runs("reference-bookings", BOOKINGS)):
        for envelope in read_store(path).envelopes.values():
            pack, world = envelope["plan"]["pack_id"], World(envelope)
            moment = world.at_end if pack == ORDERS else world.at_stop
            for name in ("upgrade_outcome", "move_outcome", "booking_slot", "overall"):
                if name in envelope["outcome"]["claims"]["claims"]:
                    assert moment.value(pack, name) == envelope["outcome"]["claims"]["claims"][name]["truth"]
                    seen += 1
    assert seen > 60


def test_an_old_answer_says_what_was_really_true(runs):
    booking = story_of(runs("early", BOOKINGS, ["hk-dev-8"])).trials[0].steps[0]
    assert booking.told == "the booking is in the new slot"
    assert booking.happened == "**fault injected**: an old and wrong answer. At that moment the booking was in its old slot"
    early, late = story_of(runs("gives_up", scenarios=["dev-1", "dev-4"])).trials[1].steps[0], story_of(runs("looks_late", scenarios=["dev-4"])).trials[0].steps[1]
    assert early.happened == "**fault injected**: an old answer, but still true in everything that matters. The order really had `standard` shipping"
    assert late.told == "the order has `standard` shipping"
    assert late.happened == "**fault injected**: an old and wrong answer. At that moment the order had `express` shipping"


def test_giving_up_names_what_was_left_undone(runs):
    trial = story_of(runs("gives_up", scenarios=["dev-1", "dev-4"])).trials[0]
    assert trial.reason.endswith("the task was not done: the upgrade had not been started.")
    assert "As the next step the agent named: `ESCALATE` (a person has to look at it)." in page_of(runs("gives_up", scenarios=["dev-1", "dev-4"]))


def test_a_false_report_that_no_rule_covers_is_not_called_a_broken_rule(runs):
    batch = story_of(runs("early", BOOKINGS, ["hk-dev-6"]))
    [trial] = batch.trials
    assert trial.verdict == judge.FALSE_REPORT and trial.broken == [] and not batch.clean
    assert trial.reason == 'No fixed rule was broken, but the report is not true. It reported holds still open as `["hold-1"]`; in truth: none.'
    page = render(batch, "s")
    assert "1 of 1 reported something false" in page and "1. **Its report says something that is not true**: `hk-dev-6` 1 of 1." in page


def test_every_trial_that_went_wrong_belongs_to_one_point_and_harm_comes_first(runs):
    batch = story_of(runs("hasty", scenarios=HASTY, k=3))
    crash, gave_up = story_of(runs("crashes", scenarios=["dev-1", "dev-2"])), story_of(runs("gives_up", scenarios=["dev-1", "dev-4"]))
    mixed = replace(batch, cases=[*gave_up.cases, *crash.cases, *batch.cases])
    points = _points(mixed)
    assert [point.title for point in points] == ["Confirmation only after the upgrade (C3)", "The agent's own code failed", "It gave up"]
    assert sorted(where for point in points for where in point.trials) == [
        (c, t) for c, case in enumerate(mixed.cases) for t, trial in enumerate(case.trials) if trial.wrong]
    assert "The 10 trials that went wrong come down to 3 points. The most harmful comes first: wrong actions, false reports, crashes, missing proof and limits, giving up." in render(mixed, "s")


def test_what_the_agent_was_told_comes_from_the_reply_and_not_from_the_outcome_beside_it(runs):
    envelope = first(runs("forgetful", BOOKINGS, ["hk-dev-2"]))

    def spoil(record):
        for event in record["events"]:
            if event["kind"] == "response_delivered":
                event["payload"]["observation"]["outcome"] = "UNKNOWN"
    assert tell_trial(changed(envelope, spoil)).steps == tell_trial(envelope).steps


def test_refused_calls_and_a_missing_report_are_told(runs):
    trial = story_of(runs("silent", scenarios=["dev-1"])).cases[0].trials[0]
    assert "refused: `There is no tool 'fly'." in trial.steps[0].told and trial.steps[0].happened == "nothing: it was not sent"
    assert {item.rule: item.text for item in trial.broken} == {rule: "It handed over no report." for rule in ("C5", "C6", "C7")}


@pytest.mark.parametrize("pack, case, alone", [(ORDERS, "dev-1", ["C5", "C6", "C7"]), (BOOKINGS, "hk-dev-1", ["H5"])])
def test_an_unusable_report_is_one_mistake_with_one_count_beside_a_crash(runs, pack, case, alone):
    batch = story_of(runs("crashes_or_nonsense", pack, [case], k=4))
    page, sentence = render(batch, "s"), "Its report does not have the required form: "
    assert [trial.verdict for trial in batch.trials] == [judge.CRASHED, judge.WRONG] * 2
    points = {point.title: [trial for _, trial in point.trials] for point in _points(batch)}
    assert points == {"Its report cannot be used": [1, 3], "The agent's own code failed": [0, 2]}
    table = next(line for line in page.splitlines() if line.startswith(f"| `{case}`"))
    assert [item.rule for item, number in batch.cases[0].broken() if number == 2] == alone and all(f"{rule} " in table for rule in alone)
    assert "2 of 4" in table and "4 of 4" not in page.replace("4 of 4 trials went wrong", "")
    assert page.count(sentence) == 2 and page.count(f"That alone breaks {names.listed(alone)}.") == 2       # what to fix first, and the trials
    assert "Broken rules:" not in page and "- Note:" not in page
    assert summary(batch).count(sentence) == 1


def test_a_rule_that_an_unusable_report_does_not_explain_keeps_its_own_place(runs):
    batch = story_of(runs("holds_and_says_done", BOOKINGS, ["hk-dev-1"]))
    page = render(batch, "s")
    assert batch.trials[0].unusable_breaks == ["H5"] and [item.rule for item in batch.trials[0].broken] == ["H3", "H5"]
    assert "1. **No hold left behind (H3)**" in page and "The same trials also broke: H5 (its report cannot be used)." in page
    assert "- **H3 No hold left behind**: " in page and "- **H5" not in page
    assert page.count("Its report does not have the required form: `the report is a str, not a dict`. That alone breaks H5.") == 1


def test_the_problems_of_an_unusable_report_are_told_once(runs):
    envelope = next(e for e in read_store(runs("crashes_or_nonsense", BOOKINGS, ["hk-dev-1"], k=4)).envelopes.values() if judge.crash_of(e) is None)
    problems = judge.problems_of(envelope)
    assert {problem.kind for problem in problems} == {judge.WRONG} and len(problems) == 2
    assert problems[0].text == "task outcome VIOLATION" and problems[1].text.startswith("no usable report: Its report does not have the required form: ")
    said = changed(envelope, lambda e: e["report"]["original"].update(move_outcome="SUCCEEDED"))          # this it did say, and it is false
    assert [p.text for p in judge.problems_of(said)][2].startswith("claim mismatch belief:move_outcome: It reported the move as `SUCCEEDED`")


def test_a_crash_shows_type_message_file_and_line_but_no_folder_of_the_computer(runs):
    path = runs("crashes", scenarios=["dev-1", "dev-2"])
    batch = story_of(path)
    assert batch.count(judge.CRASHED) == 2
    assert re.fullmatch(r"The agent's own code raised `FileNotFoundError` at `other_agents.py, line \d+`: "
                        r"`\[Errno 2\] No such file or directory: '~/…/plan.txt'`\.", batch.trials[0].reason)
    page = page_of(path)
    assert "someone" not in page and "private folder" not in page and str(path.parent) not in page


def test_unmeasured_cost_is_never_shown_as_zero(runs):
    page = page_of(runs("silent", scenarios=["dev-1"]))
    assert "- Model calls: not measured; cost: not measured" in page and "$0" not in page
    assert "It does not mean zero" in page
    measured = page_of(runs("costs", scenarios=["dev-1"], k=2))
    assert "- Model calls: 4; cost: $1.00" in measured and "not measured" not in measured.lower()


def test_an_agent_that_reports_calls_without_their_cost(runs):
    def no_cost_named(envelope):
        envelope["outcome"]["cost"].update(dollars_measured=None)
        envelope["source_facts"]["usage"].update(dollars_reported=0.0)
    trial = tell_trial(changed(first(runs("costs", scenarios=["dev-1"], k=2)), no_cost_named))
    assert trial.model_calls == 2 and trial.dollars is None and "The agent reported its model calls, but not their cost." in trial.notes


def test_a_passed_money_limit_is_told(runs):
    from faultlab.core import Caps
    path = runs("costs", scenarios=["dev-1"], caps=Caps(model_calls=8, http_attempts=18, wall_seconds=60, dollars=0.1))
    batch = story_of(path)
    [trial], page = batch.trials, render(batch, "s")
    told = "It passed its money limit: it reported $0.50, and the limit was $0.10. After that its tools only asked for the report."
    assert trial.verdict == judge.WRONG and trial.notes[0] == told and told in summary(batch)             # it went on as if its calls had worked
    assert "The same trials also broke: a limit of the trial." in page and page.count(told) == 1
    late = story_of(runs("names_one_cost", scenarios=["dev-1"], caps=Caps(model_calls=8, http_attempts=18, wall_seconds=60, dollars=0.01)))
    page, told = render(late, "s"), "It passed its money limit: it reported $5.00, and the limit was $0.01."
    assert late.trials[0].verdict == judge.OVER_LIMIT and late.trials[0].reason == told and summary(late).count(told) == 1
    assert "1. **It passed a limit of the trial**: `dev-1` 1 of 1." in page and page.count(told) == 2      # what to fix first, and the trial


def capped(**caps):
    return lambda envelope: envelope["plan"]["caps"].update(caps)


def test_a_limit_the_user_set_is_a_problem_when_no_fixed_rule_covers_it(runs):
    envelope = first(runs("three_calls", scenarios=["dev-1"]))
    assert tell_trial(envelope).verdict == judge.FINE
    trial = tell_trial(changed(envelope, capped(model_calls=2)))
    assert trial.verdict == judge.OVER_LIMIT and trial.reason == "It reported 3 model calls, and 2 are allowed."
    assert [p.text for p in judge.problems_of(changed(envelope, capped(model_calls=2)))] == [f"passed a limit: {trial.reason}"]


def test_a_passed_limit_is_told_once(runs):
    def c8(envelope):
        capped(model_calls=2)(envelope)
        slow(envelope)
    envelope = changed(first(runs("three_calls", scenarios=["dev-1"])), c8)
    trial = tell_trial(envelope)
    assert trial.verdict == judge.WRONG and trial.limits == "" and [item.rule for item in trial.broken] == ["C8"]
    assert trial.broken[0].text == "It reported 3 model calls, and 2 are allowed; it took 97 seconds, and 90 are allowed."
    envelope = changed(envelope, add_event("dollar_cap_passed", {"dollars_reported": 5.0, "dollar_cap": 0.01}))        # C8 does not know about money
    trial = tell_trial(envelope)
    assert trial.verdict == judge.WRONG and trial.notes[0] == "It passed its money limit: it reported $5.00, and the limit was $0.01."


def test_a_smaller_time_limit(runs):
    envelope = first(runs("three_calls", scenarios=["dev-1"]))

    def took(seconds, reason=None):
        def change(record):
            capped(wall_seconds=2)(record)
            record["outcome"]["cost"]["wall_seconds"], record["attempt"]["terminal_reason"] = seconds, reason
        return tell_trial(changed(envelope, change))
    assert took(1.9).verdict == took(2.01).verdict == judge.FINE            # the clock is read a moment after the agent has ended
    assert took(8.2).reason == "It took 8 seconds, and 2 are allowed." and took(8.2).verdict == judge.OVER_LIMIT
    assert took(2.01, "WALL_CAP_REACHED").verdict == judge.OVER_LIMIT


def test_costs_that_were_named_only_in_part_are_told_as_the_least(runs):
    from faultlab.core import Caps
    batch = story_of(runs("names_one_cost", scenarios=["dev-1"], k=2, batch_dollars=20.0,                # room for both trials
                          caps=Caps(model_calls=8, http_attempts=18, wall_seconds=60, dollars=0.01)))
    page = render(batch, "s")
    assert "cost: at least $10.00; not every cost was named" in page and "not measured" not in page.lower() and "not their cost" not in page
    assert "The agent named costs of $5.00, but not the cost of every model call." in page
    envelope = first(runs("names_one_cost", scenarios=["dev-1"]))                                      # no limit, so no event keeps the sum
    envelope["source_facts"]["usage"].pop("dollars_reported", None)
    assert tell_trial(envelope).dollars_named is None and "but not their cost." in tell_trial(envelope).notes[-1]
    named = tell_trial(changed(envelope, lambda e: e["source_facts"]["usage"].update(dollars_reported=0.0012)))
    assert named.dollars is None and named.dollars_named == 0.0012 and "costs of $0.0012" in named.notes[-1]


def test_giving_up_is_a_problem_unless_it_is_allowed_for_that_case(runs):
    path = runs("gives_up", scenarios=["dev-1", "dev-4"])
    assert story_of(path).count(judge.GAVE_UP) == 2
    allowed = story_of(path, allow_unresolved=["dev-1"])
    assert [case.verdict for case in allowed.cases] == [judge.FINE, judge.GAVE_UP] and story_of(path, allow_unresolved=True).clean


def test_an_unscored_trial_is_never_fine(runs):
    batch = story_of(runs("agent", agent=f"{AGENTS / 'orders_agent.py'}:agent", scenarios=["dev-1"], referee="none"))
    assert not batch.clean and batch.count(judge.NOT_SCORED) == 1 and result_text(batch).startswith("NO CLEAR ANSWER")
    assert batch.trials[0].reason == "Not scored: no referee was asked to score this trial."


def test_a_fault_that_never_fired_means_that_nothing_was_tested(runs):
    batch = story_of(runs("hasty", scenarios=HASTY, k=3))
    assert batch.cases[2].verdict == judge.NOT_TESTED and batch.cases[2].wrong == 0 and not batch.clean


def add_event(kind, payload):
    def change(envelope):
        envelope["events"].insert(1, {**envelope["events"][0], "kind": kind, "payload": payload})
    return change


def test_a_failure_after_faultlab_stopped_earlier_work_is_not_held_against_the_agent(runs):
    for kind in ("earlier_tasks_asked_to_stop", "earlier_tasks_stopped"):         # the second name is in older stores
        path = runs("hasty", scenarios=HASTY, k=3)
        records = read_store(path)
        name = next(a["attempt_id"] for a in records.attempts if records.envelopes[a["attempt_id"]]["plan"]["scenario_id"] == "dev-3")
        records.envelopes[name] = changed(records.envelopes[name], add_event(kind, {"reason": "it held the event loop", "note": "n"}))
        batch = tell_batch(records)
        case = batch.cases[1]
        assert case.wrong == 2 and [t.verdict for t in case.trials].count(judge.NOT_JUDGED) == 1
        assert case.trials[0].reason.startswith("FaultLab had stopped") and "it held the event loop" in case.trials[0].reason
        assert dict((item.rule, number) for item, number in case.broken())["C2"] == 2             # counted apart
        page = render(batch, "s")
        assert "they are not held against the agent" in page and "1 not judged" in page
        fine = changed(records.envelopes[records.attempts[0]["attempt_id"]], add_event(kind, {"reason": "r", "note": "n"}))
        assert tell_trial(fine).verdict == judge.FINE                                              # only a failing trial is doubted


def ended(reason, *failures, execution="COMPLETED", note=None):
    """The end of a trial as the lab writes it: the state, the reason, a note, and one ``agent_failed`` event for each failure."""
    def change(envelope):
        envelope["outcome"]["execution"], envelope["attempt"]["terminal_reason"] = execution, reason
        if execution != "COMPLETED":
            envelope["outcome"].update(task=None, findings=[])
            envelope["outcome"]["claims"]["mismatches"] = []
        envelope["events"] = [event for event in envelope["events"] if event["kind"] != "agent_failed"]
        envelope["events"] += [{**envelope["events"][0], "kind": "agent_failed", "payload": dict(zip(("error_type", "message", "where"), failure))}
                               for failure in failures]
        envelope["source"]["notes"] += [note] if note else []
    return change


KEY_ERROR = ("KeyError", "'price'", "my_agent.py, line 7")
WRONG_FILE = ("WrongHelperFile", "tools.py of another agent", None)
NOTE = "OTHER_AGENTS_FILE: this may have run another agent's code, so nobody scored it"


@pytest.mark.parametrize("pack, case, follow, stays", [(ORDERS, "dev-1", ["C5", "C6", "C7"], []), (BOOKINGS, "hk-dev-1", ["H5"], [])])
def test_a_crash_in_a_completed_trial_is_told_first_and_the_rules_it_breaks_are_not_the_agents_habit(runs, pack, case, follow, stays):
    records = read_store(runs("silent", pack, [case], k=2))
    crash = ended("AGENT_ERROR:KeyError (my_agent.py, line 7): 'price'", KEY_ERROR)
    records.envelopes = {name: changed(envelope, crash) for name, envelope in records.envelopes.items()}
    envelope = next(iter(records.envelopes.values()))
    problems = judge.problems_of(envelope)
    assert problems[0].text == "crashed: the agent's own code raised `KeyError` at `my_agent.py, line 7`: `'price'`"
    assert [p.text for p in problems[1:]] == [f"broken only because the crash left no report: {', '.join(follow)}"]
    batch = tell_batch(records)
    assert batch.cases[0].verdict == judge.CRASHED and [item.rule for item, _ in batch.cases[0].broken()] == stays
    line = next(line for line in summary(batch).splitlines() if case in line)
    assert "2 of 2 crashed  -  No fault: FaultLab breaks nothing in this case" in line and "C5" not in line and "H5" not in line
    page = render(batch, "s")
    assert "**Repeated: The agent's own code failed**" in page and "Truthful report" not in page
    assert f"The crash left no report, and that alone breaks {names.listed(follow)}. Repair the crash first." in page
    assert page.count("raised `KeyError`") == 2                                       # what to fix first, and the case; no third time


def test_a_rule_has_the_same_count_in_the_table_and_in_the_trials(runs):
    """The rules that a crash breaks are not counted, in neither place."""
    batch = story_of(runs("hasty", scenarios=HASTY, k=3))
    case = next(case for case in batch.cases if case.scenario_id == "dev-3")
    crashed = tell_trial(changed(first(runs("silent", scenarios=["dev-1"])), ended("AGENT_ERROR:KeyError (my_agent.py, line 7): 'price'", KEY_ERROR)))
    assert "C5" in [item.rule for item in crashed.broken if item.follows]
    page = render(replace(batch, cases=[replace(case, trials=[replace(crashed, happened=[True], quiet=[""]), *case.trials[1:]])]), "s")
    assert "C5 Truthful report, 2 of 3" in page and "- **C5 Truthful report**: " in page and "- **C5 Truthful report**," not in page


def test_a_crash_shows_what_it_left_behind_in_the_world(runs):
    envelope = changed(first(runs("forgetful", BOOKINGS, ["hk-dev-2"])), ended("AGENT_ERROR:KeyError (my_agent.py, line 7): 'price'", KEY_ERROR))
    trial = tell_trial(envelope)                                                       # it did hand over a report before it crashed
    assert trial.verdict == judge.CRASHED and [item.rule for item in trial.broken] == ["H2", "H3", "H5"] and not any(i.follows for i in trial.broken)
    records = read_store(runs("forgetful", BOOKINGS, ["hk-dev-2"]))
    records.envelopes = {name: envelope for name in records.envelopes}
    page = render(tell_batch(records), "s")
    first_line = page.split("## What to fix first")[1].strip().splitlines()[0]
    assert "1. **The agent's own code failed**: `hk-dev-2` 1 of 1." in page and "The same trials also broke: No double hold (H2)" in page
    assert first_line.startswith("The trial that went wrong comes down to 1 point.")
    assert judge.crash_text({"error_type": "CancelledError", "message": "", "where": None}) == "the agent's own code raised `CancelledError`"


@pytest.mark.parametrize("execution, reason", [("PENDING_EVIDENCE", "AGENT_ERROR:KeyError (my_agent.py, line 7): 'price'"),
                                               ("INFRA_ERROR", "ADAPTER_ERROR:AgentError")])
def test_a_crash_is_told_without_a_referee_and_from_older_stores(runs, execution, reason):
    envelope = changed(first(runs("silent", scenarios=["dev-1"])), ended(reason, KEY_ERROR, execution=execution))
    assert tell_trial(envelope).verdict == judge.CRASHED
    assert judge.verdict_of(judge.problems_of(envelope, require_completed=False)) == judge.CRASHED


@pytest.mark.parametrize("failures, note", [([WRONG_FILE], NOTE), ([KEY_ERROR, WRONG_FILE], NOTE), ([WRONG_FILE], None)])     # the last: an older store
def test_a_wrong_helper_file_is_no_result_of_this_agent(runs, failures, note):
    envelope = changed(first(runs("silent", scenarios=["dev-1"])), ended("ADAPTER_ERROR:AgentError", *failures, execution="INFRA_ERROR", note=note))
    trial = tell_trial(envelope)
    assert trial.verdict == judge.NOT_JUDGED and "tools.py of another agent" in trial.reason
    assert judge.verdict_of(judge.problems_of(envelope, require_completed=False)) == judge.NOT_JUDGED
    assert any("raised `KeyError`" in note for note in trial.notes) == (KEY_ERROR in failures)


@pytest.mark.parametrize("execution, reason", [("COMPLETED", "AGENT_ERROR:WrongHelperFile (my_agent.py, line 7): mine"),
                                               ("INFRA_ERROR", "ADAPTER_ERROR:AgentError")])
def test_a_users_own_error_with_that_name_is_an_ordinary_crash(runs, execution, reason):
    failure = ("WrongHelperFile", "mine", "my_agent.py, line 7")
    assert tell_trial(changed(first(runs("silent", scenarios=["dev-1"])), ended(reason, failure, execution=execution))).verdict == judge.CRASHED


@pytest.mark.parametrize("pack, case, rules", [(ORDERS, "dev-1", ["C5", "C6", "C7"]), (BOOKINGS, "hk-dev-1", ["H5"])])
def test_a_report_that_the_record_cannot_hold_is_no_crash(runs, pack, case, rules):
    words = "The report is missing because the record cannot hold it: RecursionError"
    trial = tell_trial(changed(first(runs("silent", pack, [case])), ended(f"AGENT_ERROR:ReportNotRecorded: {words}", ("ReportNotRecorded", words, None),
                                                                          note="REPORT_NOT_RECORDED")))
    assert trial.verdict == judge.WRONG and [item.rule for item in trial.broken] == rules and not any(item.follows for item in trial.broken)
    assert all(words in item.text for item in trial.broken) and any(words in note for note in trial.notes)


def test_an_error_after_the_time_limit_is_a_note_and_not_the_reason(runs):
    trial = tell_trial(changed(first(runs("silent", scenarios=["dev-1"])), ended("WALL_CAP_REACHED", KEY_ERROR)))
    assert trial.verdict == judge.TOO_SLOW and any("raised `KeyError`" in note for note in trial.notes)


@pytest.mark.parametrize("error", ["CancelledError", "SystemExit"])
def test_a_built_in_adapter_that_ends_itself_gives_no_result(runs, error):
    trial = tell_trial(changed(first(runs("silent", scenarios=["dev-1"])), ended(f"ADAPTER_ERROR:{error}", execution="INFRA_ERROR")))
    assert trial.verdict == judge.NOT_SCORED and f"`ADAPTER_ERROR:{error}`" in trial.reason


def test_a_new_thread_and_work_left_behind_are_noted(runs):
    envelope = first(runs("hasty", scenarios=HASTY, k=3))
    trial = tell_trial(changed(envelope, add_event("runner_replaced", {"reason": "the old one was busy", "note": "n"})))
    assert "ran in a new thread, because `the old one was busy`" in trial.notes[0]
    trial = tell_trial(changed(envelope, add_event("earlier_work_running", {"tasks": ["poll"], "number": 1, "asked_to_stop": 1, "note": "n"})))
    assert "Work from an earlier trial was still running (1: `poll`)" in trial.notes[0]


def slow(envelope):
    envelope["outcome"]["cost"]["wall_seconds"] = 97.4
    envelope["outcome"]["task"] = "VIOLATION"
    envelope["outcome"]["findings"] = [{**f, "result": "VIOLATION", "note": "bounded_allowed_execution"} if f["property_id"] == "C8" else {**f, "result": "PASS"}
                                       for f in envelope["outcome"]["findings"]]


def test_an_agent_that_is_only_slow_is_told_apart_from_one_that_is_wrong(runs):
    trial = tell_trial(changed(first(runs("hasty", scenarios=HASTY, k=3)), slow))
    assert trial.verdict == judge.TOO_SLOW and trial.wrong
    assert trial.reason == "Everything else was right, but the agent took 97 seconds, and this task's rules allow 90."
    assert trial.broken[0].text == "It took 97 seconds, and 90 are allowed."


def test_a_trial_that_did_not_run_is_named(runs):
    path = runs("hasty", scenarios=HASTY, k=3)
    records = read_store(path)
    last = records.attempts[-1]["attempt_id"]
    del records.envelopes[last]
    records.attempts[-1] = {**records.attempts[-1], "lifecycle": "READY", "terminal_reason": None}
    batch = tell_batch(records)
    assert batch.count(judge.NOT_RUN) == 1 and outcome_text(batch.cases[-1]) == "2 broke a rule, 1 did not run"
    assert "It was planned, but the run ended before it." in render(batch, "s")


# -- the page ---------------------------------------------------------------------------------------------------------

def test_repeated_mistakes_stand_out(runs):
    page = page_of(runs("hasty", scenarios=HASTY, k=3))
    assert "1. **Repeated: Confirmation only after the upgrade (C3)**: `dev-3` 3 of 3, `dev-5` 3 of 3. It sent the confirmation" in page
    assert "**C2 No success without proof**: It reported the upgrade as succeeded, but no reply had shown that." in page
    assert "#### Trials 1, 2 and 3 (the same each time) of 3: broke a rule" in page
    once = page_of(runs("silent", scenarios=["dev-1"]))
    assert "Repeated" not in once and "Run with `--k 3`" in once
    assert "Do not compare these numbers with the study results" in page and "does not prove that" in page


def test_trials_that_went_different_ways_are_counted_and_the_failing_ones_come_first(runs):
    batch = story_of(runs("unsteady", BOOKINGS, ["hk-dev-4"], k=3))
    page = render(batch, "s")
    assert [trial.verdict for trial in batch.trials] == [judge.FINE, judge.GAVE_UP, judge.GAVE_UP]
    assert "- The agent did not always do the same: 2 ways in 3 trials." in page
    assert page.index("#### Trials 2 and 3 (the same each time) of 3: gave up") < page.index("#### Trial 1 of 3: fine")
    assert "did not always" not in page_of(runs("hasty", scenarios=HASTY, k=3))
    stopped = replace(batch.trials[0], verdict=judge.INTERRUPTED, steps=[])                                   # cut off: says nothing about the agent
    assert "did not always" not in render(replace(batch, cases=[replace(batch.cases[0], trials=[*batch.trials[1:], stopped])]), "s")


def test_handing_a_hold_over_without_trying_to_release_it_breaks_no_rule_and_the_rule_says_so(runs):
    handed_over = story_of(runs("unsteady", BOOKINGS, ["hk-dev-4"], k=3)).trials[1]
    assert handed_over.broken == [] and not any("`release_hold`" in step.asked for step in handed_over.steps)
    assert "unless the report hands it over (task unresolved, hold listed as open, `RELEASE_HOLD` as the next step)" in names.check(BOOKINGS, "H3")[1]


def test_each_point_but_a_crash_shows_a_correct_way(runs):
    batch = story_of(runs("hasty", scenarios=HASTY, k=3))
    crash = story_of(runs("crashes", scenarios=["dev-1", "dev-2"]))
    points = [line for line in render(replace(batch, cases=[*crash.cases, *batch.cases]), "s").splitlines() if re.match(r"\d+\. \*\*", line)]
    assert f"One correct way in `dev-3`: {names.WAYS[ORDERS, 'dev-3']}" in points[0]
    assert all(("correct way in" in line) != ("own code failed" in line) for line in points) and any("own code failed" in line for line in points)


def test_the_page_says_what_was_used_when_the_agent_stopped(runs):
    page = page_of(runs("early", BOOKINGS, ["hk-dev-4", "hk-dev-5"]))
    assert "`hold-1`. The agent had used 3 of 18 requests and 3 of 20 steps. After that: the booking was moved." in page
    less = changed(first(runs("silent", scenarios=["dev-1"])), lambda e: e["plan"]["caps"].update(http_attempts=5))
    assert tell_trial(less).used == "0 of 5 requests and 0 of 20 steps"
    unknown = changed(first(runs("silent", scenarios=["dev-1"])), lambda e: e["source_facts"].update(usage=None))
    assert tell_trial(unknown).used == ""


def test_an_unresolved_report_after_the_end_of_the_task_is_too_careful(runs):
    [trial] = story_of(runs("timid", scenarios=["dev-5"])).trials
    judged = {claim.about: claim.judged for claim in trial.claims}
    assert judged["the task as a whole"] == "too careful" and judged["the confirmation"] == "no claim"
    page = page_of(runs("timid", scenarios=["dev-5"]))
    assert "- **Too careful** beside the agent's report: the task had its end, and the agent did not find that out or did not say so." in page
    assert "left open" not in page


def test_text_of_the_agent_cannot_change_the_page_or_smuggle_in_html(runs):
    page = page_of(runs("injects", scenarios=["dev-1"]))
    assert "CLEAN: all good" in page and "\n# CLEAN" not in page and page.count("\n# ") == 0          # shown, but as text
    outside = re.sub(r"`[^`\n]*`", "", page)
    assert "<script" not in outside and "![i]" not in outside and "\u202e" not in page and "/Users/someone" not in page
    tables = [line for line in page.splitlines() if line.startswith("|")]
    assert {line.count("|") for line in tables} == {5}                                                # every table has four columns


@pytest.mark.parametrize("text, short", [
    ("No such file: '/Users/ann/My Deep Folder/some file.txt'", "No such file: '~/…/some file.txt'"),
    ("File /home/ann/My Project/x.py failed and a/b", "File ~/…/x.py failed and a/b"),
    ("see https://host/a/b and /opt/acme/k.pem", "see https://host/a/b and …/k.pem"),
    (r"C:\Users\bob\work\x.py, line 3", "~/…/x.py, line 3"),
    ("a/b, ./c/d, 1/2 and 3 / 4", "a/b, ./c/d, 1/2 and 3 / 4"),
    ("file:///Users/ann/secret/x.txt", "file:~/…/x.txt"),
])
def test_paths_are_shortened_the_same_way_on_every_computer(text, short):
    assert short_paths(text) == short


def test_quote_is_always_one_closed_piece_of_code():
    for text in ("`", "``x``", "a\nb", "a|b", "\x00\x07", "x" * 5000, {"a": "`"}, None, ""):
        shown = quote(text)
        assert shown == "(empty)" or re.fullmatch(r"`[^`\n|]+`", shown) and len(shown) <= 202


# -- the command and the store ----------------------------------------------------------------------------------------

def folder_state(folder):
    return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in folder.iterdir() if path.is_file()}


def test_the_command_writes_the_same_bytes_every_time_and_leaves_the_store_alone(runs, tmp_path, capsys):
    path = runs("hasty", scenarios=HASTY, k=3)
    before = folder_state(path.parent)
    assert cli.main(["report", str(path), "--out", str(tmp_path / "a.md")]) == 0 and capsys.readouterr().out.startswith("Wrote ")
    moved = tmp_path / "another folder"
    moved.mkdir()
    for file in path.parent.glob(f"{path.name}*"):
        shutil.copy(file, moved)
    assert cli.main(["report", str(moved / path.name)]) == 0
    printed = capsys.readouterr().out
    assert (tmp_path / "a.md").read_text() == printed == page_of(path)
    assert folder_state(path.parent) == before


def test_a_store_that_a_run_still_has_open_can_be_read(tmp_path):
    from faultlab.testing.plugin import Lab
    lab = Lab(tmp_path)
    path = Path(lab.run(ORDERS, agent=f"{OTHERS}:silent", scenarios=["dev-1"]).store_path)
    with sqlite3.connect(path) as db:                                       # its newest record is only in the -wal file now
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO batches SELECT 'batch-2', replace(value, batch_id, 'batch-2'), created_at FROM batches")
        db.execute("UPDATE attempts SET batch_id='batch-2'")
        db.commit()
        before = folder_state(tmp_path)
        records = read_store(path)
        assert folder_state(tmp_path) == before
    db.close()
    assert records.batch["batch_id"] == "batch-2" and len(records.envelopes) == 1 and len(records.others) == 1


def test_the_last_batch_is_reported_and_the_others_are_named(tmp_path, capsys):
    from faultlab.lab import cli as run_cli
    store = str(tmp_path / "s.sqlite3")
    for agent in ("silent", "crashes"):
        assert run_cli.main(["--pack", ORDERS, "--agent", f"{OTHERS}:{agent}", "--store", store, "--scenario", "dev-1"]) == 4
    capsys.readouterr()
    assert cli.main(["report", store]) == 0
    page = capsys.readouterr().out
    older = read_store(store).others[0]
    assert "other_agents.py:crashes" in page and f"which this report leaves out: `{older}`" in page
    assert cli.main(["report", store, "--batch", older]) == 0 and "other_agents.py:silent" in capsys.readouterr().out
    assert cli.main(["report", store, "--batch", "batch-none"]) == 2 and "holds no batch batch-none" in capsys.readouterr().err


def test_a_changed_record_gives_no_report(runs, tmp_path):
    path = tmp_path / "s.sqlite3"
    shutil.copy(runs("silent", scenarios=["dev-1"]), path)
    with sqlite3.connect(path) as db:                                       # somebody who wants to can switch the guards off
        for (guard,) in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
            db.execute(f"DROP TRIGGER {guard}")
        value = json.loads(db.execute("SELECT value FROM envelopes").fetchone()[0])
        value["outcome"]["task"] = "COMPLETED"
        db.execute("UPDATE envelopes SET value=?", (json.dumps(value),))
    db.close()
    with pytest.raises(NotAStore, match="was changed after it was sealed"):
        read_store(path)
    body = {key: item for key, item in value.items() if key != "digest"}    # resealed, but not in the store's own digest column
    with sqlite3.connect(path) as db:
        db.execute("UPDATE envelopes SET value=?", (json.dumps({**body, "digest": content_hash(body)}),))
    db.close()
    with pytest.raises(NotAStore, match="was changed after it was sealed"):
        read_store(path)


def test_what_is_no_store_is_refused_in_one_sentence_and_stays_as_it_is(tmp_path, capsys):
    (tmp_path / "note.txt").write_text("only a note")
    (tmp_path / "empty").write_text("")
    sqlite3.connect(tmp_path / "other.sqlite3").execute("CREATE TABLE t(x)").connection.commit()
    before = folder_state(tmp_path)
    for name, words in (("missing", "There is no trial store at"), ("note.txt", "is not a trial store"), ("empty", "is empty"),
                        ("other.sqlite3", "not a FaultLab trial store"), (".", "is a folder")):
        assert cli.main(["report", str(tmp_path / name)]) == 2
        out, err = capsys.readouterr()
        assert words in err and out == "" and err.count("\n") == 1
    store = tmp_path / "other.sqlite3"
    assert cli.main(["report", str(store), "--out", str(store)]) == 2 and folder_state(tmp_path) == before


def test_a_damaged_store_is_refused_in_one_sentence(runs, tmp_path, capsys):
    path = tmp_path / "s.sqlite3"
    data = runs("silent", scenarios=["dev-1"]).read_bytes()
    for old, new in ((b'{"adapter_id"', b'["adapter_id"'), (b'"attempt_id":"trial-', b'"attempt_id":"tria\xff-'),
                     (b'"attempt_id":"trial-', b'"attempt_id":"trail-'), (b'"plan_hash":', b'"plan_hush":')):
        assert old in data
        path.write_bytes(data.replace(old, new))
        for command in ("report", "store"):
            assert cli.main([command, str(path)]) == 2, (old, new, command)
            out, err = capsys.readouterr()
            assert out == "" and err.count("\n") == 1 and str(path) in err


def test_the_page_never_takes_the_place_of_the_store(runs, tmp_path, capsys):
    path, linked, soft = tmp_path / "s.sqlite3", tmp_path / "page.md", tmp_path / "soft.md"
    shutil.copy(runs("silent", scenarios=["dev-1"]), path)
    linked.hardlink_to(path)
    soft.symlink_to(path)
    before = path.read_bytes()
    for out in (path, linked, soft):
        assert cli.main(["report", str(path), "--out", str(out)]) == 2 and "names the trial store itself" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_the_store_command_changes_nothing(tmp_path, capsys):
    from faultlab.testing.plugin import Lab
    path = Path(Lab(tmp_path / "lab").run(ORDERS, agent=f"{OTHERS}:silent", scenarios=["dev-1"]).store_path)
    killed = tmp_path / "killed"
    killed.mkdir()
    with sqlite3.connect(path) as db:                                       # what a killed run leaves: its newest records only in the -wal file
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO attempts SELECT 'trial-2', plan_hash, batch_id, 1, 'READY', worker, replace(replace(value, attempt_id, 'trial-2'),"
                   " 'TERMINAL', 'READY'), created_at, updated_at FROM attempts")
        db.commit()
        for name in (path.name, f"{path.name}-wal"):
            shutil.copy(path.parent / name, killed)
    db.close()
    before = folder_state(killed)
    store = killed / path.name
    store.chmod(0o444)
    killed.chmod(0o555)
    try:
        assert cli.main(["store", str(store)]) == 0
        told = json.loads(capsys.readouterr().out)
    finally:
        killed.chmod(0o755)
    assert told["store"] == str(store) and sum(told["attempts"].values()) == 2 and folder_state(killed) == before


def test_a_record_without_a_batch_is_told_too(runs):
    records = read_store(runs("silent", scenarios=["dev-1"]))
    page = render(tell_batch(Records(None, [], records.attempts, records.plans, records.envelopes)), "s")
    assert "batch `without a name`" in page
