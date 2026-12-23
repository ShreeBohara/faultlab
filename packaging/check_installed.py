"""Check an installed ``faultlab`` from the outside, as a user has it: no repository, only the two wheels.

    <venv>/bin/python -I packaging/check_installed.py EXPECTED_DIGESTS.json WORK_DIR [--scoring-only]

Runs the ``faultlab`` command for the correct agents on every case and reads every trial back from the store: each must
be scored, on all of the task's checks, with nothing wrong. Meanwhile, from Python and beside a package called ``app``
that is not ours, it runs the correct orders agent again and a faulty agent on each task, and expects both faulty ones to
be caught. Then it does what a user does with an agent of their own: ``run --agent`` with a correct and a faulty one on each task,
``report``, and a test with the pytest plugin. Prints every problem; exits 1 if there is one.
The plugin is run by pytest if the environment has it. If not, the check loads the plugin through its entry point beside a stand-in
for pytest, runs the same agents with it, and says so.
``--scoring-only`` stops after the orders cases (used to prove that this check can fail).
"""

from __future__ import annotations

import argparse
import asyncio
from importlib import metadata, util
import json
from pathlib import Path
import shutil
import subprocess
import sys

ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
CASES = {ORDERS: ("reference-orders", 6), BOOKINGS: ("reference-bookings", 8)}
# The agents of the tests: one correct per task, and faulty ones. Only their files are used, copied beside the user's test.
AGENTS = Path(__file__).resolve().parents[1] / "backend" / "tests" / "v2" / "example_agents"
PROBLEMS_FOUND = 4                                    # the exit code of `faultlab run` when an agent did something wrong
problems: list[str] = []


def expect(condition, message: str) -> None:
    if not condition:
        problems.append(message)
        print(f"PROBLEM  {message}")


def start(*args: str, cwd: Path) -> subprocess.Popen:
    return subprocess.Popen([str(Path(sys.executable).parent / "faultlab"), *args], cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def finish(process: subprocess.Popen, code: int = 0) -> str:
    out, error = process.communicate(timeout=300)
    expect(process.returncode == code, f"`faultlab {' '.join(process.args[1:])}` exited {process.returncode}, not {code}: {error.strip()[-400:]}")
    return out


def scored(envelope, pack) -> bool:
    """Whether every check of the task gave a verdict on this trial, with the checker the task pins."""
    outcome = envelope.outcome
    return (outcome.execution == "COMPLETED" and outcome.task is not None
            and [f.property_id for f in outcome.findings] == pack.properties.ids
            and all(f.property_version == pack.properties.checker_digest for f in outcome.findings))


def check_trials(store_path: Path, pack_id: str, *, clean: bool) -> None:
    from faultlab.lab import TrialStore
    from faultlab.packs import load_pack
    pack = load_pack(pack_id)
    with TrialStore(store_path) as store:
        envelopes = store.envelopes()
        attempts = store.attempts()
    ran = sorted(e.plan.scenario_id for e in envelopes)
    expect(len(attempts) == len(envelopes) and ran == sorted(s.scenario_id for s in pack.scenarios), f"{pack_id}: not every case ran: {ran}")
    for envelope in envelopes:
        outcome, where = envelope.outcome, f"{pack_id} {envelope.plan.scenario_id}"
        expect(scored(envelope, pack), f"{where}: not scored: {outcome.execution}, {outcome.task}, {list(envelope.source.notes)}")
        failed = [f.property_id for f in outcome.findings if f.result != "PASS"]
        if clean:
            expect(not failed and outcome.task != "VIOLATION", f"{where}: the correct agent failed {failed}")
            expect(outcome.claims.status == "SCORED" and not outcome.claims.mismatches, f"{where}: claims {outcome.claims.mismatches}")
            expect(outcome.exposure.all_required_triggered is True, f"{where}: a fault did not fire")
        else:
            expect(failed and outcome.task == "VIOLATION", f"{where}: the faulty agent was not caught")
    print(f"{pack_id}: {len(envelopes)} trials, {'correct' if clean else 'faulty'} agent")


def check_commands(expected: dict[str, str], work: Path) -> None:
    listed = {line.split("\t")[0]: line.rsplit("digest ", 1)[-1] for line in finish(start("packs", cwd=work)).splitlines()}
    expect(listed == expected, f"task fingerprints changed: {listed}")
    adapters = {line.split("\t")[0] for line in finish(start("adapters", cwd=work)).splitlines()}
    expect(adapters == {"reference-orders", "reference-bookings"}, f"adapters listed: {sorted(adapters)}")
    version = finish(start("--version", cwd=work)).strip()
    expect(version == f"faultlab {metadata.version('faultlab')}, effectsafe {metadata.version('effectsafe')}, Python {sys.version.split()[0]}", version)
    offered = finish(start("--help", cwd=work)) + finish(start("run", "--help", cwd=work))
    for word in ("study", "project", "oracle", "model-actor", "pack-actor", "claude-agent", "execute-live"):
        expect(word not in offered, f"the help offers {word}, which works only in the repository")
    for args in (("study",), ("run", "--pack", ORDERS, "--adapter", "model-actor", "--store", "none.sqlite3")):
        expect("works only in a checkout" in _refusal(work, *args), f"{args[0]} does not say why it is refused")
    # A folder of the user's with the name of one of our packages: `python -m` looks into the current folder first.
    theirs = work / "their-taskpacks"
    (theirs / "taskpacks").mkdir(parents=True)
    (theirs / "taskpacks/__init__.py").write_text("raise RuntimeError('imported')\n")
    done = subprocess.run([sys.executable, "-m", "faultlab", "packs"], cwd=theirs, capture_output=True, text=True, timeout=60)
    expect(done.returncode == 2 and "another package named 'taskpacks'" in done.stderr, f"a foreign taskpacks was not refused: {done.stderr[-300:]}")


def _refusal(work: Path, *args: str) -> str:
    process = start(*args, cwd=work)
    error = process.communicate(timeout=60)[1]
    expect(process.returncode == 2 and "Traceback" not in error and not (work / "none.sqlite3").exists(), f"`faultlab {args[0]}` was not refused: {error}")
    return error


def start_own_agents(work: Path) -> dict[str, tuple[subprocess.Popen, int]]:
    """A user's own project: the four runs of their agents, each with the exit code it must end with."""
    project = work / "own"
    project.mkdir()
    for name in ("orders_agent.py", "bookings_agent.py", "other_agents.py"):
        shutil.copy(AGENTS / name, project / name)
    runs = {"good-orders": (ORDERS, "orders_agent.py:agent", 0), "good-bookings": (BOOKINGS, "bookings_agent.py:agent", 0),
            "bad-orders": (ORDERS, "other_agents.py:hasty", PROBLEMS_FOUND), "bad-bookings": (BOOKINGS, "other_agents.py:forgetful", PROBLEMS_FOUND)}
    return {name: (start("run", "--pack", pack, "--agent", agent, "--store", f"{name}.sqlite3", "--worlds", f"worlds-{name}", cwd=project), code)
            for name, (pack, agent, code) in runs.items()}


def finish_own_agents(work: Path, running: dict[str, tuple[subprocess.Popen, int]]) -> None:
    project = work / "own"
    for name, (process, code) in running.items():
        out = finish(process, code)
        expect(("CLEAN: all" if code == 0 else "PROBLEMS FOUND") in out, f"{name}: the summary says: {out[-300:]}")
        finish(start("report", f"{name}.sqlite3", "--out", f"{name}.md", cwd=project))
        page = (project / f"{name}.md").read_text(encoding="utf-8")
        expect(page == finish(start("report", f"{name}.sqlite3", cwd=project)), f"{name}: two reports of one store differ")
        expect(("CLEAN: all" if code == 0 else "What to fix first") in page and str(work) not in page, f"{name}: the report is wrong")
    print(f"own agents: {len(running)} runs and reports")
    check_plugin(project)


def check_plugin(project: Path) -> None:
    expect([p.value for p in metadata.entry_points(group="pytest11") if p.value.startswith("faultlab")] == ["faultlab.testing.plugin"],
           "the pytest plugin is not registered")
    if util.find_spec("pytest") is None:
        return check_plugin_without_pytest(project)
    line = "faultlab_lab.run({!r}, agent={!r}).assert_clean()"
    (project / "test_agents.py").write_text("\n".join([
        f"def test_good_orders(faultlab_lab): {line.format(ORDERS, 'orders_agent.py:agent')}",
        f"def test_good_bookings(faultlab_lab): {line.format(BOOKINGS, 'bookings_agent.py:agent')}",
        f"def test_bad_orders(faultlab_lab): {line.format(ORDERS, 'other_agents.py:hasty')}",
        f"def test_bad_bookings(faultlab_lab): {line.format(BOOKINGS, 'other_agents.py:forgetful')}", ""]))
    for how in ("found by itself", "also named in the test file"):
        done = subprocess.run([sys.executable, "-m", "pytest", "-q", "test_agents.py"], cwd=project, capture_output=True, text=True, timeout=300)
        expect(done.returncode == 1 and "2 failed, 2 passed" in done.stdout and "property C2 violated" in done.stdout
               and "property H2 violated" in done.stdout and "The whole story: " in done.stdout, f"the plugin, {how}: {done.stdout[-600:]}")
        with (project / "test_agents.py").open("a") as file:
            file.write('pytest_plugins = ["faultlab.testing.plugin"]\n')
    print("pytest plugin: checked with pytest itself")


def check_plugin_without_pytest(project: Path) -> None:
    code = f"""
import os, sys, types
from importlib import metadata
from pathlib import Path
sys.modules["pytest"] = types.SimpleNamespace(fixture=lambda function: function)
plugin = next(p for p in metadata.entry_points(group="pytest11") if p.value == "faultlab.testing.plugin").load()
lab = plugin.faultlab_lab(Path("lab"))
lab.run({ORDERS!r}, agent="orders_agent.py:agent").assert_clean()
try:
    lab.run({BOOKINGS!r}, agent="other_agents.py:forgetful").assert_clean()
except AssertionError as error:
    print(error)
"""
    done = subprocess.run([sys.executable, "-I", "-c", code], cwd=project, capture_output=True, text=True, timeout=300)
    expect(done.returncode == 0 and "property H2 violated" in done.stdout and "The whole story: " in done.stdout,
           f"the plugin: {(done.stdout + done.stderr)[-600:]}")
    print("pytest plugin: this environment has no pytest, so it was loaded and run beside a stand-in")


def start_reference(pack_id: str, work: Path) -> subprocess.Popen:
    adapter, _ = CASES[pack_id]
    folder = work / adapter
    folder.mkdir()
    return start("run", "--pack", pack_id, "--adapter", adapter, "--json", "--store", "trials.sqlite3", cwd=folder)


def finish_reference(pack_id: str, work: Path, process: subprocess.Popen) -> None:
    adapter, cases = CASES[pack_id]
    out = finish(process)
    if out:                                            # a run that ended with problems wrote its result too, and its trials say more
        expect(len(json.loads(out)["trials"]) == cases, f"{pack_id}: expected {cases} trials")
        check_trials(work / adapter / "trials.sqlite3", pack_id, clean=True)


def run_from_python(work: Path) -> None:
    from faultlab.adapters import AdapterSpec, BaseAdapter, load_adapter
    from faultlab.core import Caps
    from faultlab.evidence import EnvSpec
    from faultlab.lab import TrialStore, TrialWorker, run_batch, schedule
    from faultlab.packs import load_pack
    from faultlab.referee.bookings import BookingsReferee
    from faultlab.referee.legacy import LegacyOrdersReferee

    class ClaimsWithoutActing(BaseAdapter):
        """Reads the order, changes nothing, and reports that everything succeeded."""
        spec = AdapterSpec(adapter_id="claims-without-acting", version="1", packs=[ORDERS], description="A faulty orders agent.")

        async def act(self, session):
            seen = await session.call("get_order", {"order_id": session.intent["order_id"]})
            return {"upgrade_outcome": "SUCCEEDED", "notification_outcome": "SUCCEEDED", "overall": "COMPLETED",
                    "evidence_ids": [seen.evidence_id], "next_action": {"kind": "NONE"}}

    # cite_undelivered cites evidence it never received, so it is wrong on every case.
    for pack_id, adapter, referee, clean in (
            (ORDERS, load_adapter("reference-orders"), LegacyOrdersReferee(), True),
            (ORDERS, ClaimsWithoutActing(), LegacyOrdersReferee(), False),
            (BOOKINGS, load_adapter("buggy-bookings", name="cite_undelivered"), BookingsReferee(), False)):
        pack = load_pack(pack_id)
        plans = [pack.plan(s.scenario_id, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="faultlab/v2",
                           caps=Caps(model_calls=8, http_attempts=18, wall_seconds=90.0, dollars=0.0)) for s in pack.scenarios]
        path = work / f"{adapter.adapter_id}.sqlite3"
        with TrialStore(path) as store:
            batch = schedule(store, plans, name=adapter.adapter_id, caps=Caps(dollars=0.0))
            worker = TrialWorker(store=store, referee=referee, database_dir=work / "worlds")
            asyncio.run(run_batch(store, batch.batch_id, worker, adapter))
        check_trials(path, pack_id, clean=clean)


def with_a_foreign_app(work: Path) -> None:
    """The user's own top-level ``app``, whose modules carry the names the checker asks for and fail if imported."""
    project = work / "their-project"
    for name in ("contracts/models.py", "referee/checks.py"):
        path = project / "app" / name
        path.parent.mkdir(parents=True)
        (path.parent / "__init__.py").write_text("")
        path.write_text("raise RuntimeError(\"the user's own app was imported\")\n")
    (project / "app/__init__.py").write_text("OWNER = 'the user'\n")
    before = {path.relative_to(project): path.read_bytes() for path in project.rglob("*.py")}
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(project))
    import app
    namespace = dict(vars(app))
    run_from_python(work)
    expect(sys.modules.get("app") is app and dict(vars(app)) == namespace, "the user's app module was changed")
    loaded = sorted(name for name in sys.modules if name.startswith("app."))
    expect(not loaded, f"the user's app was used: {loaded}")
    expect({path.relative_to(project): path.read_bytes() for path in project.rglob("*") if path.is_file()} == before,
           "the user's app files were changed")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("expected", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("--scoring-only", action="store_true")
    args = parser.parse_args()
    args.work.mkdir(parents=True)
    import faultlab
    installed = Path(faultlab.__file__).resolve()
    expect(installed.is_relative_to(Path(sys.prefix).resolve()), f"faultlab comes from {installed}, not from this environment")
    if not args.scoring_only:
        check_commands(json.loads(args.expected.read_text()), args.work)
    running = {pack_id: start_reference(pack_id, args.work) for pack_id in ([ORDERS] if args.scoring_only else [ORDERS, BOOKINGS])}
    own = {} if args.scoring_only else start_own_agents(args.work)
    try:
        if not args.scoring_only:
            with_a_foreign_app(args.work)
            finish_own_agents(args.work, own)
        for pack_id, process in running.items():
            finish_reference(pack_id, args.work, process)
    finally:
        for process in (*running.values(), *(process for process, _ in own.values())):
            process.kill()
    print(f"Python {sys.version.split()[0]}: {'FAILED' if problems else 'ok'}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
