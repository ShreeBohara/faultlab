"""``faultlab report``: what a sealed trial shows, told in plain words, from the record alone."""
import copy
import json
from pathlib import Path
import re
import shutil
import sqlite3

import pytest

from faultlab import __main__ as cli
from faultlab.core import content_hash
from faultlab.packs import load_packs
from faultlab.report import outcome_text, render, result_text, summary
from faultlab.view import judge, names
from faultlab.view.reading import NotAStore, Records, quote, read_store, short_paths
from faultlab.view.story import tell_batch, tell_trial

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
            made[key] = Path(lab.run(pack, agent=agent or f"{OTHERS}:{name}", scenarios=scenarios, k=k, **options).store_path)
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
    assert slow.world == ["The booking was in the new slot.", "No hold was left behind."] and all(claim.fits for claim in slow.claims)
    assert [step.told for step in rejected.steps].count("error 503, `TRANSIENT_UNAVAILABLE`") == 2
    assert any("sent again automatically" in step.asked for step in rejected.steps)
    assert "hold-1" in rejected.steps[-1].asked and rejected.steps[-1].happened == "`hold-1` was released"


def test_the_story_of_a_forgotten_hold(runs):
    trial = story_of(runs("forgetful", BOOKINGS, ["hk-dev-2"])).cases[0].trials[0]
    assert trial.verdict == judge.WRONG and [item.rule for item in trial.broken] == ["H2", "H3", "H5"]
    lost = trial.steps[1]
    assert lost.told == "no answer (it timed out)" and "a hold was made, and the agent was never told its name" in lost.happened
    assert trial.world[1] == "1 hold was still blocking a place: one the agent was never told about."
    assert {claim.about: claim.fits for claim in trial.claims}["holds still open"] is False


def test_what_happens_after_the_agent_stopped_is_told_apart(runs):
    trial = story_of(runs("hasty", scenarios=HASTY, k=3)).cases[3].trials[0]
    assert trial.world[0] == "The upgrade had been accepted and was still running." and trial.later == ["the upgrade was rejected"]
    assert [item.rule for item in trial.broken] == ["C2", "C3", "C5", "C6"]
    assert "It reported the upgrade as `SUCCEEDED`; in truth: it was rejected." in trial.broken[2].text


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
    assert "- Model calls: 4; cost: $1.0000" in measured and "not measured" not in measured.lower()


def test_an_agent_that_reports_calls_without_their_cost(runs):
    envelope = changed(first(runs("costs", scenarios=["dev-1"], k=2)), lambda e: e["outcome"]["cost"].update(dollars_measured=None))
    trial = tell_trial(envelope)
    assert trial.model_calls == 2 and trial.dollars is None and "The agent reported its model calls, but not their cost." in trial.notes


def test_a_passed_money_limit_is_told(runs):
    from faultlab.core import Caps
    path = runs("costs", scenarios=["dev-1"], caps=Caps(model_calls=8, http_attempts=18, wall_seconds=60, dollars=0.1))
    assert any("passed its money limit: it reported $0.5000, and the limit was $0.1000" in note for note in story_of(path).trials[0].notes)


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
    assert f"The crash left no report, and that alone breaks {', '.join(follow)}. Repair the crash first." in page
    assert page.count("raised `KeyError`") == 2                                       # what to fix first, and the case; no third time


def test_a_crash_shows_what_it_left_behind_in_the_world(runs):
    envelope = changed(first(runs("forgetful", BOOKINGS, ["hk-dev-2"])), ended("AGENT_ERROR:KeyError (my_agent.py, line 7): 'price'", KEY_ERROR))
    trial = tell_trial(envelope)                                                       # it did hand over a report before it crashed
    assert trial.verdict == judge.CRASHED and [item.rule for item in trial.broken] == ["H2", "H3", "H5"] and not any(i.follows for i in trial.broken)
    records = read_store(runs("forgetful", BOOKINGS, ["hk-dev-2"]))
    records.envelopes = {name: envelope for name in records.envelopes}
    first_line = render(tell_batch(records), "s").split("## What to fix first")[1].strip().splitlines()[0]
    assert first_line.startswith("- The agent's own code failed: `hk-dev-2` 1 of 1.")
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
    assert "- **Repeated: Truthful report (C5)**: `dev-3` 3 of 3, `dev-5` 3 of 3." in page
    assert "**C2 No success without proof**, 3 of 3: It reported the upgrade as succeeded, but no reply had shown that." in page
    assert "#### Trials 1, 2 and 3 (the same each time) of 3: broke a rule" in page
    once = page_of(runs("silent", scenarios=["dev-1"]))
    assert "Repeated" not in once and "Run with `--k 3`" in once
    assert "cannot be compared with the study results" in page and "does not prove that" in page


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


def test_a_record_without_a_batch_is_told_too(runs):
    records = read_store(runs("silent", scenarios=["dev-1"]))
    page = render(tell_batch(Records(None, [], records.attempts, records.plans, records.envelopes)), "s")
    assert "batch `without a name`" in page
