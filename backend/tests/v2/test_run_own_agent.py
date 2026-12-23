"""``faultlab run --agent``: a user's own agent from the command line, scored, with an exit code that tells the truth."""
import ast
from datetime import date
import json
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import textwrap
import time
import tomllib
from types import SimpleNamespace

import pytest

from faultlab import __main__ as cli
from faultlab.adapters import registry
from faultlab.agents import process
from faultlab.lab import TrialStore, cli as run_cli
from faultlab.lab.worker import FILES_CHANGED, OTHER_AGENTS_FILE
from faultlab.view import judge
from faultlab.view.names import BOOKINGS, ORDERS

ROOT = Path(__file__).resolve().parents[3]
AGENTS = Path(__file__).parent / "example_agents"
OTHERS = AGENTS / "other_agents.py"
GOOD = {ORDERS: f"{AGENTS / 'orders_agent.py'}:agent", BOOKINGS: f"{AGENTS / 'bookings_agent.py'}:agent"}


@pytest.fixture
def run(tmp_path, capsys):
    def run(*argv, pack=ORDERS, store=None):
        code = cli.main(["run", "--store", str(store or tmp_path / "trials.sqlite3"), "--pack", pack, *argv])
        return code, *capsys.readouterr()
    return run


def result(run, *argv, **options):
    code, out, err = run(*argv, "--json", **options)
    return code, json.loads(out), err


# -- scored by default, and the exit codes ----------------------------------------------------------------------------

@pytest.mark.parametrize("pack, cases", [(ORDERS, ["dev-1", "dev-5"]), (BOOKINGS, ["hk-dev-2"])])
def test_a_correct_agent_is_scored_without_being_asked_and_ends_with_0(run, pack, cases):
    code, summary, _ = result(run, "--agent", GOOD[pack], *[part for case in cases for part in ("--scenario", case)], pack=pack)
    assert code == summary["exit_code"] == 0 and summary["problems"] == 0
    assert [t["verdict"] for t in summary["trials"]] == ["fine"] * len(cases) and all(t["task"] for t in summary["trials"])


@pytest.mark.parametrize("pack, agent, case", [(ORDERS, "hasty", "dev-3"), (BOOKINGS, "forgetful", "hk-dev-2"), (ORDERS, "crashes", "dev-1")])
def test_an_agent_with_a_mistake_ends_with_4_and_never_with_1(run, pack, agent, case):
    code, out, _ = run("--agent", f"{OTHERS}:{agent}", "--scenario", case, "--k", "2", pack=pack)
    assert code == run_cli.EXIT_PROBLEMS == 4
    line = next(line for line in out.splitlines() if case in line)
    assert line.startswith("  FAIL") and "2 of 2" in line and "PROBLEMS FOUND: 2 of 2 trials went wrong, in 1 of 1 cases." in out
    assert "faultlab report " in out


def test_the_registered_adapters_are_scored_by_default_too(run):
    code, summary, _ = result(run, "--adapter", "reference-bookings", "--scenario", "hk-dev-1", pack=BOOKINGS)
    assert code == 0 and summary["trials"][0]["task"] == "COMPLETED"


def test_an_unscored_run_is_never_reported_as_fine(run):
    code, out, _ = run("--agent", GOOD[ORDERS], "--scenario", "dev-1", "--referee", "none")
    assert code == 3 and "CLEAN" not in out and "NO CLEAR ANSWER" in out and "1 of 1 not scored" in out


def test_giving_up_ends_with_4_unless_it_is_allowed(run):
    agent = ("--agent", f"{OTHERS}:gives_up", "--scenario", "dev-1")
    assert run(*agent)[0] == 4 and run(*agent, "--allow-unresolved", "dev-1")[0] == 0 and run(*agent, "--allow-unresolved", "all")[0] == 0
    assert run(*agent, "--allow-unresolved", "dev-2")[0] == 4
    code, _, err = run(*agent, "--allow-unresolved", "dev-22")
    assert code == 2 and "names no case" in err


@pytest.mark.parametrize("verdicts, code", [
    ([judge.FINE], 0), ([judge.WRONG, judge.FINE], 4), ([judge.TOO_SLOW], 4), ([judge.OVER_LIMIT], 4), ([judge.NOT_SCORED, judge.WRONG], 4), ([judge.NOT_JUDGED, judge.FINE], 3),
    ([judge.NOT_TESTED], 3), ([judge.NOT_SCORED], 3), ([judge.WRONG, judge.NOT_RUN], 3), ([judge.NOT_RUN], 3)])
def test_the_exit_code_of_every_mix(verdicts, code):
    story = SimpleNamespace(count=lambda *kinds: sum(v in kinds for v in verdicts), clean=all(v == judge.FINE for v in verdicts))
    assert run_cli.exit_code(story) == code


# -- limits, and what the record says ---------------------------------------------------------------------------------

def test_an_own_agent_has_no_money_limit_and_twice_the_time_unless_the_user_says_so(run, tmp_path):
    result(run, "--agent", f"{OTHERS}:costs", "--model", "some-model", "--scenario", "dev-1", "--k", "2")
    result(run, "--agent", f"{OTHERS}:costs", "--dollars", "0.6", "--wall-seconds", "20", "--scenario", "dev-1")
    with TrialStore(tmp_path / "trials.sqlite3") as store:
        limited, free, _ = sorted(store.envelopes(), key=lambda envelope: envelope.plan.caps.wall_seconds)
    assert free.plan.caps.dollars is None and free.plan.caps.wall_seconds == 180 and free.plan.agent.model == "some-model"
    assert free.outcome.cost.dollars_measured == 0.5 and limited.plan.caps.dollars == 0.6 and limited.plan.caps.wall_seconds == 20


@pytest.mark.parametrize("agent, limits, words", [
    ("names_one_cost", ("--dollars", "0.01", "--batch-dollars", "20"), "It passed its money limit: it reported $5.00, and the limit was $0.01."),
    ("three_calls", ("--model-calls", "2"), "It reported 3 model calls, and 2 are allowed.")])
def test_a_limit_that_the_user_set_and_the_agent_passed_ends_with_4(run, agent, limits, words):
    code, out, _ = run("--agent", f"{OTHERS}:{agent}", "--scenario", "dev-1", "--k", "2", *limits)
    assert code == 4 and "2 of 2 passed a limit" in out and out.count(words) == 1 and "PROBLEMS FOUND" in out


def test_a_passed_money_limit_usually_ends_the_run_with_3(run):
    agent = ("--agent", f"{OTHERS}:names_every_cost", "--scenario", "dev-1", "--k", "3", "--dollars", "0.01")
    code, out, _ = run(*agent)                                              # the first trial has used up the money of all three
    assert code == 3 and "PROBLEMS FOUND: 1 of 3 trials went wrong" in out and "2 did not run" in out
    assert "It passed its money limit: it reported $5.00, and the limit was $0.01." in out


def test_the_offered_report_judges_as_the_run_did(run, capsys):
    code, out, _ = run("--agent", f"{OTHERS}:gives_up", "--scenario", "dev-1", "--allow-unresolved", "dev-1")
    offered = [shlex.split(line.split(":", 1)[1]) for line in out.splitlines() if "faultlab report" in line]
    assert code == 0 and len(offered) == 2 and all("--allow-unresolved" in words for words in offered)
    assert cli.main(offered[0][1:]) == 0 and "**CLEAN" in capsys.readouterr().out


def test_costs_above_a_limit_of_zero_end_the_batch_in_sentences(run):
    code, out, err = run("--agent", f"{OTHERS}:costs", "--dollars", "0", "--scenario", "dev-1", "--scenario", "dev-5")
    assert code == 3 and "BATCH_DOLLAR_CAP" in err and "Traceback" not in err and "1 did not run" in out


# -- standard output holds the result only ----------------------------------------------------------------------------

def test_what_the_agent_prints_never_ends_up_in_the_json(tmp_path):
    """In a process of its own, because an agent can print in ways that a test's own capture does not see."""
    done = subprocess.run([sys.executable, "-m", "faultlab", "run", "--store", str(tmp_path / "s.sqlite3"), "--pack", ORDERS, "--agent",
                           f"{OTHERS}:prints", "--scenario", "dev-1", "--json"], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0 and json.loads(done.stdout)["trials"][0]["verdict"] == "fine"
    for words in ("from print", "from the real stdout", "from the file descriptor", "from another program"):
        assert words in done.stderr and words not in done.stdout


def test_a_program_that_calls_the_command_gets_its_output_back(tmp_path, capfd, monkeypatch):
    """With a real standard output, as a program has it: the agent prints in a process of its own, which knows no other."""
    before = open(1, "w", closefd=False)
    monkeypatch.setattr(sys, "stdout", before)
    code = cli.main(["run", "--store", str(tmp_path / "s.sqlite3"), "--pack", ORDERS, "--agent", f"{OTHERS}:prints", "--scenario", "dev-1", "--json"])
    out, err = capfd.readouterr()
    assert code == 0 and json.loads(out)["exit_code"] == 0 and "from print" in err and sys.stdout is before
    print("mine again", flush=True)
    assert capfd.readouterr().out == "mine again\n"


def test_ctrl_c_while_the_file_loads_for_the_first_time_is_one_sentence(tmp_path):
    (tmp_path / "my_agent.py").write_text("from pathlib import Path\nimport time\nPath(__file__).with_name('loads').touch()\ntime.sleep(600)\n")
    command = subprocess.Popen([sys.executable, "-m", "faultlab", "run", "--store", str(tmp_path / "s.sqlite3"), "--pack", ORDERS, "--agent",
                                f"{tmp_path / 'my_agent.py'}:agent"], cwd=ROOT, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        end = time.monotonic() + 60
        while not (tmp_path / "loads").exists() and time.monotonic() < end:
            time.sleep(0.05)
        command.send_signal(signal.SIGINT)
        _, err = command.communicate(timeout=60)
    finally:
        command.kill()
    assert command.returncode == 130 and err == "Interrupted before the first trial: nothing ran\n" and not (tmp_path / "s.sqlite3").exists()


# -- an agent whose trial has no result, but not through a fault of the agent ------------------------------------------------------------------

@pytest.mark.parametrize("code, options, words", [
    ("""from pathlib import Path
        import time
        SEEN = Path(__file__).with_name("loaded once")
        if SEEN.exists(): time.sleep(600)
        SEEN.touch()
        def agent(task): return {}""", (), "the agent's process never got ready, so the agent did not get its task. Either its file took more than two minutes to load"),
    ("""from pathlib import Path
        def agent(task):
            with open(__file__, "a") as file: file.write("# more")
            raise ValueError("the first trial")""", ("--k", "2"),
     "a file of the agent changed during the run, so this trial did not have the same code as the others: `my_agent.py changed after"),
    ("""from pathlib import Path
        import sys
        sys.path.insert(0, str(Path(__file__).parent / "src"))
        def agent(task):
            Path(__file__).with_name("src").mkdir(exist_ok=True)
            with open(Path(__file__).parent / "src/faultlab_test_late.py", "a") as file: file.write("# more")
            import faultlab_test_late
            raise ValueError("the first trial")""", ("--k", "2"),
     "a file of the agent changed during the run, so this trial did not have the same code as the others: `src/faultlab_test_late.py changed after"),
], ids=["not ready", "changed file", "changed helper"])
def test_the_page_says_in_plain_words_why_a_trial_of_an_agent_has_no_result(run, tmp_path, capsys, monkeypatch, code, options, words):
    monkeypatch.setattr(process, "LOAD_SECONDS", 5 if not options else process.LOAD_SECONDS)
    (tmp_path / "my_agent.py").write_text(textwrap.dedent("        " + code))
    status, out, _ = run("--agent", f"{tmp_path / 'my_agent.py'}:agent", "--scenario", "dev-1", *options)
    changed = "--k" in options
    notes = [envelope.source.notes for envelope in TrialStore(tmp_path / "trials.sqlite3").envelopes()][-1]
    assert (FILES_CHANGED in notes) == changed and OTHER_AGENTS_FILE not in notes
    assert status == (4 if changed else 3)                                     # in one of them, the first trial did crash
    assert cli.main(["report", str(tmp_path / "trials.sqlite3")]) == 0
    page = capsys.readouterr().out
    assert f"Not scored: {words}" in page and "ADAPTER_ERROR" not in page
    assert "another agent" not in page and "WrongHelperFile" not in page
    assert ("own code raised `ValueError`" in page) == changed and page.count("own code raised") == (page.count("own code raised `ValueError`"))


# -- refused in one sentence, with nothing left behind ----------------------------------------------------------------

@pytest.mark.parametrize("argv, words", [
    (("--agent", "missing.py:agent"), "missing.py"),
    (("--agent", f"{OTHERS}:nobody"), "has no function 'nobody'"),
    (("--agent", GOOD[ORDERS], "--k", "0"), "at least 1"),
    (("--agent", GOOD[ORDERS], "--dollars", "nan"), "0 or more"),
    (("--agent", GOOD[ORDERS], "--dollars", "inf"), "Leave it out"),
    (("--agent", GOOD[ORDERS], "--batch-dollars", "1"), "needs --dollars too"),
    (("--agent", GOOD[ORDERS], "--wall-seconds", "0"), "above 0"),
    (("--agent", GOOD[ORDERS], "--execute-live"), "not to --agent"),
    (("--agent", GOOD[ORDERS], "--rule-policy", "p.json"), "not to --agent"),
    (("--agent", GOOD[ORDERS], "--referee", "bookings"), "scores bookings"),
    (("--adapter", "reference-orders", "--batch-dollars", "-1"), "0 or more"),
    (("--adapter", "reference-orders", "--batch-dollars", "nan"), "0 or more"),
    (("--adapter", "reference-orders", "--batch-dollars", "inf"), "0 or more"),
    (("--adapter", "reference-orders", "--model-calls", "-1"), "0 or more"),
    (("--adapter", "buggy-bookings"), "which buggy agent"),
])
def test_a_request_that_makes_no_sense_is_refused(run, tmp_path, argv, words):
    code, out, err = run(*argv)
    assert code == 2 and out == "" and words in err and "Traceback" not in err and err.strip().count("\n") == 0
    assert list(tmp_path.iterdir()) == []


def test_exactly_one_of_agent_and_adapter(run):
    for argv in ((), ("--agent", GOOD[ORDERS], "--adapter", "reference-orders")):
        with pytest.raises(SystemExit) as stopped:
            run(*argv)
        assert stopped.value.code == 2


def test_a_store_path_that_cannot_be_a_store_is_refused_and_left_alone(run, tmp_path):
    note = tmp_path / "note.txt"
    note.write_text("only a note")
    for path, words in ((tmp_path, "is a folder"), (note, "not a trial store"), (note / "s.sqlite3", "note.txt is a file")):
        code, _, err = run("--adapter", "reference-orders", "--scenario", "dev-1", store=path)
        assert code == 2 and words in err
    assert cli.main(["store", str(note)]) == 2 and cli.main(["replay", str(tmp_path / "none"), "--store", str(tmp_path / "r")]) == 2
    assert [path.name for path in tmp_path.iterdir()] == ["note.txt"] and note.read_text() == "only a note"


def test_a_bundle_never_takes_the_place_of_the_store(run, tmp_path):
    store, linked = tmp_path / "s.sqlite3", tmp_path / "linked.zip"
    agent = ("--adapter", "reference-orders", "--scenario", "dev-1")
    assert run(*agent, "--bundle", str(store), store=store)[0] == 2 and not store.exists()
    assert run(*agent, store=store)[0] == 0
    linked.hardlink_to(store)
    before = store.read_bytes()
    for bundle in (store, linked, tmp_path / "S.SQLITE3"):                  # the last one is the same file on many Macs and on Windows
        code, _, err = run(*agent, "--bundle", str(bundle), store=store)
        assert code == 2 and "names the trial store itself" in err
    assert store.read_bytes() == before


def test_what_a_broken_agent_file_says_cannot_steer_the_terminal(run, tmp_path):
    (tmp_path / "bad.py").write_text("raise ValueError('a\\x1b[2J\\x07\\nCLEAN: all fine\\u202e')")
    code, out, err = run("--agent", f"{tmp_path / 'bad.py'}:agent")
    assert code == 2 and out == "" and err.count("\n") == 1 and "CLEAN: all fine" in err and not any(c in err for c in "\x1b\x07\u202e")


def test_a_damaged_spend_ledger_refuses_the_paid_run(run, monkeypatch, tmp_path):
    from app.config import Settings
    prices, ledger = tmp_path / "prices.json", tmp_path / "ledger.sqlite3"
    prices.write_text(json.dumps({"schema": "faultlab-pricing-table/v1", "entries": [
        {"ref": "openai:gpt-5-mini", "input_per_million": 0.25, "output_per_million": 2.0, "verified": True,
         "verified_on": date.today().isoformat(), "source": "test"}]}))
    ledger.write_text("this file was a ledger once" * 100)
    before = ledger.read_bytes()
    settings = Settings(openai_api_key="not-a-key", faultlab_actor_model="openai:gpt-5-mini", faultlab_pricing_table=str(prices))
    monkeypatch.setattr(Settings, "from_env", lambda **_: settings)
    monkeypatch.setattr(Settings, "spend_ledger_path", ledger)              # over the scratch ledger that every test gets
    monkeypatch.setattr("app.providers.runtime.RuntimeProvider.complete", lambda *_, **__: pytest.fail("Sent a call"))
    code, out, err = run("--adapter", "model-actor", "--model", "openai:gpt-5-mini", "--execute-live", "--dollars", "0.05")
    assert code == 2 and out == "" and "spend ledger cannot be read" in err and "Traceback" not in err
    assert ledger.read_bytes() == before and sorted(path.name for path in tmp_path.iterdir()) == ["ledger.sqlite3", "prices.json"]


def test_replay_refuses_bookings_and_says_why(run, tmp_path, capsys):
    result(run, "--adapter", "reference-bookings", "--scenario", "hk-dev-1", pack=BOOKINGS)
    assert cli.main(["replay", str(tmp_path / "trials.sqlite3"), "--store", str(tmp_path / "again.sqlite3")]) == 2
    assert "works only for orders.upgrade_then_confirm/v1" in capsys.readouterr().err and not (tmp_path / "again.sqlite3").exists()


def test_the_adapters_import_nothing_of_the_command_line_or_the_report():
    """The record of an agent's code follows these imports, also those inside a function. A new word on a page must not change it."""
    package = ROOT / "faultlab"

    def file_of(name):
        path = ROOT / Path(*name.split("."))
        return next((file for file in (path / "__init__.py", path.with_suffix(".py")) if file.is_file()), None)

    def imported(file):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                assert node.level == 0, f"{file}: this test does not follow relative imports"
                yield from (node.module, *(f"{node.module}.{alias.name}" for alias in node.names))
            elif isinstance(node, ast.Import):
                yield from (alias.name for alias in node.names)
    seen, to_read = set(), sorted((package / "adapters").glob("*.py"))
    while to_read:
        file = to_read.pop()
        if file not in seen:
            seen.add(file)
            to_read += [found for name in imported(file) if name.split(".")[0] == "faultlab" and (found := file_of(name))]
    names = {file.relative_to(package).as_posix() for file in seen}
    assert {"surroundings.py", "adapters/registry.py", "lab/session.py"} <= names                      # the search does follow imports
    assert not [name for name in names if name.startswith("view/") or name in ("__main__.py", "report.py", "lab/cli.py")]


# -- an installed FaultLab offers only what works there ---------------------------------------------------------------

@pytest.fixture
def installed(monkeypatch):
    monkeypatch.setattr(cli, "in_repository", lambda: False)
    monkeypatch.setattr(registry, "in_repository", lambda: False)


def test_an_install_leaves_out_what_needs_the_repository(run, installed, capsys):
    assert registry.adapter_ids() == ["reference-orders", "reference-bookings", "buggy-bookings"]
    assert cli.main(["--help"]) == 0
    text = capsys.readouterr().out
    assert not any(word in text for word in ("study", "project", "oracle", "model-actor")) and "report" in text
    for name in ("study", "project", "oracle"):
        assert cli.main([name]) == 2 and "works only in a checkout" in capsys.readouterr().err
    for name in registry.REPOSITORY_ONLY:
        code, _, err = run("--adapter", name, "--model", "a:b", "--execute-live", "--dollars", "1")
        assert code == 2 and "works only in a checkout" in err
    with pytest.raises(SystemExit):
        run_cli.main(["--help"])
    text = capsys.readouterr().out
    assert "--agent" in text and not any(word in text for word in ("--execute-live", "--rule-policy", "model-actor", "claude-agent"))


def test_the_repository_offers_everything(capsys):
    assert cli.main([]) == 2
    text = capsys.readouterr().out
    assert all(word in text for word in ("study", "project", "oracle"))
    assert registry.adapter_ids() == list(registry.ADAPTERS)


@pytest.mark.parametrize("name", ["taskpacks", "effectsafe"])
def test_a_users_own_folder_with_our_name_is_refused_and_never_imported(tmp_path, name):
    package = tmp_path / name
    package.mkdir()
    (package / "__init__.py").write_text("raise RuntimeError('the user\\'s package was imported')\n")
    script = f"import sys; sys.path[:0] = [{str(tmp_path)!r}, {str(ROOT)!r}]; from faultlab.__main__ import main; sys.exit(main(sys.argv[1:]))"
    for argv, code in ((["run", "--pack", BOOKINGS, "--adapter", "reference-bookings", "--store", "s.sqlite3"], 2), (["packs"], 2), (["--version"], 0)):
        done = subprocess.run([sys.executable, "-c", script, *argv], cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert done.returncode == code and "Traceback" not in done.stderr
        assert code == 0 or f"another package named '{name}'" in done.stderr
    assert not (tmp_path / "s.sqlite3").exists()


def test_the_version_names_faultlab_effectsafe_and_python(capsys):
    import effectsafe
    import faultlab
    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out == f"faultlab {faultlab.__version__}, effectsafe {effectsafe.__version__}, Python {sys.version.split()[0]}\n"


def test_the_wheel_leaves_out_the_adapters_that_an_install_does_not_offer():
    settings = tomllib.loads((ROOT / "pyproject.toml").read_text())
    left_out = settings["tool"]["hatch"]["build"]["exclude"]
    for name in registry.REPOSITORY_ONLY:
        assert f"/{registry.ADAPTERS[name][0].replace('.', '/')}.py" in left_out
    # The name is the module's own path, so that pytest takes the entry point and ``pytest_plugins`` for one plugin.
    assert settings["project"]["entry-points"]["pytest11"] == {"faultlab.testing.plugin": "faultlab.testing.plugin"}
