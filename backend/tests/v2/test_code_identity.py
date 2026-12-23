"""The sealed identity names the code that ran: change one byte of any part and it changes, copy it elsewhere and it does not.

Each case runs real trials in a program of its own, on a copy of the package. Which file a part consists of is the test's own
list, so a part that the worker forgets fails here.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from faultlab.core import tree_digest
from faultlab.core.digests import OWN_PACKAGES

pytestmark = pytest.mark.slow(part=5)                  # a program of its own for every changed file

ROOT = Path(__file__).resolve().parents[3]
ORDERS, BOOKINGS = "orders.upgrade_then_confirm/v1", "bookings.move_with_hold/v1"
CHECKS = ("contracts/models.py", "contracts/task_text.py", "referee/checks.py")
AGENT = """
import my_helper
def agent(task):
    return my_helper.REPORT
"""
RUN = """
import asyncio, json, sys
from pathlib import Path
root, out, cases = sys.argv[1], Path(sys.argv[2]), json.loads(sys.argv[3])
sys.path[:0] = [root] + ([root + "/backend"] if len(sys.argv) > 4 else [])
from faultlab.adapters import load_adapter
from faultlab.evidence import EnvSpec
from faultlab.lab import TrialStore, TrialWorker, run_batch, schedule
from faultlab.packs import load_pack
import faultlab
assert Path(faultlab.__file__).is_relative_to(root)
answers = {}
for name, pack_id, scenario, adapter, scored in cases:
    if adapter.endswith(":agent"):
        from faultlab.agents import load_agent
        adapter = load_agent(adapter)
    else:
        adapter = load_adapter(adapter)
    referee = None
    if scored and pack_id.startswith("orders"):
        from faultlab.referee.legacy import LegacyOrdersReferee as Referee
        referee = Referee()
    elif scored:
        from faultlab.referee.bookings import BookingsReferee as Referee
        referee = Referee()
    pack = load_pack(pack_id)
    with TrialStore(out / f"{name}.sqlite3") as store:
        plan = pack.plan(scenario, agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="t")
        batch = schedule(store, [plan], name=name)
        [envelope] = asyncio.run(run_batch(store, batch.batch_id, TrialWorker(store=store, referee=referee), adapter))
    ours = sorted(name for name in sys.modules if name.partition(".")[0] in ("faultlab", "effectsafe", "taskpacks"))
    answers[name] = {"identity": envelope.outcome.identity.model_dump(), "ran": envelope.source_facts["world"]["configuration"], "loaded": ours,
                     "execution": envelope.outcome.execution, "task": envelope.outcome.task, "notes": envelope.source.notes,
                     "text": envelope.model_dump_json()}
(out / "answers.json").write_text(json.dumps(answers))
"""


def copy_of_the_package(target: Path, installed: bool = False) -> Path:
    """What an install holds, or a checkout: the checks are copied byte for byte and never read here."""
    ignored = shutil.ignore_patterns("__pycache__", "research", "tests", "cases", "*.json", "*.md", "*.toml", "_orders_checks")
    for name in OWN_PACKAGES:
        shutil.copytree(ROOT / name, target / name, ignore=ignored)
    if installed:
        private = target / "faultlab" / "referee" / "_orders_checks"
        shutil.copytree(ROOT / "packaging" / "orders_checks", private)
        for path in CHECKS:
            shutil.copyfile(ROOT / "backend" / "app" / path, private / path)
    else:
        for part in ("contracts", "referee"):
            shutil.copytree(ROOT / "backend" / "app" / part, target / "backend" / "app" / part, ignore=ignored)
        shutil.copyfile(ROOT / "backend" / "app" / "__init__.py", target / "backend" / "app" / "__init__.py")
    (target / "agent").mkdir()
    (target / "agent" / "my_agent.py").write_text(AGENT)
    (target / "agent" / "my_helper.py").write_text("REPORT = {}\n")
    return target


def run(root: Path, *cases) -> dict:
    out = root / "out"
    out.mkdir(exist_ok=True)
    cases = [[name, pack, scenario, adapter.replace("ROOT", str(root)), scored] for name, pack, scenario, adapter, scored in cases]
    done = subprocess.run([sys.executable, "-c", RUN, str(root), str(out), json.dumps(cases)], text=True, capture_output=True, cwd=root,
                          env={**os.environ, "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1"}, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads((out / "answers.json").read_text())


ON_ORDERS = ("orders", ORDERS, "dev-1", "reference-orders", True)
ON_BOOKINGS = ("bookings", BOOKINGS, "hk-dev-1", "reference-bookings", True)
OWN = ("own", ORDERS, "dev-1", "ROOT/agent/my_agent.py:agent", True)
UNSCORED = ("unscored", ORDERS, "dev-1", "reference-orders", False)
EVERYTHING = (ON_ORDERS, ON_BOOKINGS, OWN, UNSCORED)

# file -> the trials whose identity must change, and the part of it that must say so
PARTS = {
    "faultlab/lab/worker.py": ({"orders", "bookings", "own", "unscored"}, "worker"),
    "faultlab/lab/session.py": ({"orders", "bookings", "own", "unscored"}, "session"),
    "faultlab/lab/transport.py": ({"orders", "bookings", "own", "unscored"}, "transport"),
    "faultlab/env/kernel/dispatch.py": ({"orders", "bookings", "own", "unscored"}, "kernel"),
    "faultlab/env/kernel/clock.py": ({"orders", "bookings", "own", "unscored"}, "kernel"),
    "effectsafe/journal.py": ({"orders", "bookings", "own", "unscored"}, "effectsafe"),
    "effectsafe/rules.py": ({"orders", "bookings", "own", "unscored"}, "effectsafe"),
    "faultlab/core/canonical.py": ({"orders", "bookings", "own", "unscored"}, "core"),
    "faultlab/evidence/models.py": ({"orders", "bookings", "own", "unscored"}, "evidence"),
    "faultlab/packs/base.py": ({"orders", "bookings", "own", "unscored"}, "lab"),
    "faultlab/packs/orders/handler.py": ({"orders", "own", "unscored"}, "pack"),
    "faultlab/packs/bookings/handler.py": ({"bookings", "own"}, None),         # the bridge of an own agent has the texts of both tasks
    "taskpacks/bookings_move_with_hold/world.py": ({"bookings", "own"}, None),
    "faultlab/packs/bookings/views.py": ({"bookings"}, "referee"),
    "faultlab/referee/legacy.py": ({"orders", "own"}, "referee"),
    "faultlab/referee/bookings.py": ({"bookings"}, "referee"),
    "backend/app/contracts/models.py": ({"orders", "own"}, "orders_checks"),
    "backend/app/contracts/task_text.py": ({"orders", "own"}, "orders_checks"),
    "faultlab/referee/oracle/core.py": ({"orders", "bookings", "own", "unscored"}, "oracle"),
    "faultlab/referee/oracle/orders.py": ({"orders", "own", "unscored"}, "oracle"),
    "faultlab/referee/oracle/bookings.py": ({"bookings"}, "oracle"),
    "faultlab/adapters/base.py": ({"orders", "bookings", "own", "unscored"}, "adapter"),
    "faultlab/adapters/reference.py": ({"orders", "unscored"}, "adapter"),
    "taskpacks/bookings_move_with_hold/reference.py": ({"bookings"}, "adapter"),
    **{f"faultlab/agents/{name}.py": ({"own"}, "adapter")
       for name in ("__init__", "loading", "task", "runner", "function_agent", "own_files", "briefs")},
    "agent/my_agent.py": ({"own"}, "agent"),
    "agent/my_helper.py": ({"own"}, "agent"),
}

@pytest.fixture(scope="module")
def originals(tmp_path_factory):
    """The same trials from two folders of a checkout and from what an install holds."""
    here = copy_of_the_package(tmp_path_factory.mktemp("here"))
    there = copy_of_the_package(tmp_path_factory.mktemp("another folder"))
    installed = copy_of_the_package(tmp_path_factory.mktemp("installed"), installed=True)
    with ThreadPoolExecutor(2) as pool:
        first, second, third = pool.map(lambda root: run(root, *EVERYTHING), (here, there, installed))
    return here, first, second, third


def test_an_unchanged_copy_in_another_folder_and_an_install_have_the_same_identity(originals):
    here, first, second, installed = originals
    for name, answer in first.items():
        assert answer["identity"] == second[name]["identity"] == installed[name]["identity"], name
        assert answer["ran"] == second[name]["ran"] == installed[name]["ran"], name
        assert answer["ran"]["code"]["not_certain"] == [] and str(here.parent) not in answer["text"], name
        assert not any(note.startswith("CODE_NOT_CERTAIN") for note in answer["notes"]), name
        assert answer["identity"]["kernel_digest"] == tree_digest(here / "faultlab" / "env" / "kernel")
    assert first["orders"]["task"] == first["bookings"]["task"] == "COMPLETED"
    assert len({answer["ran"]["code"]["digest"] for answer in first.values()}) == 4


def test_a_trial_that_nobody_scored_names_no_referee(originals):
    _, first, _, _ = originals
    assert first["orders"]["ran"]["scored_by"] == {"referee": "faultlab.referee.legacy.LegacyOrdersReferee",
                                                   "oracle": "faultlab.referee.oracle.orders.score"}
    unscored = first["unscored"]
    assert unscored["execution"] == "PENDING_EVIDENCE" and unscored["ran"]["scored_by"]["referee"] is None
    assert unscored["ran"]["code"]["parts"]["referee"] is None and "orders_checks" not in unscored["ran"]["code"]["parts"]
    same = {name for name, digest in unscored["ran"]["code"]["parts"].items() if digest == first["orders"]["ran"]["code"]["parts"][name]}
    assert same == set(unscored["ran"]["code"]["parts"]) - {"referee"}


def test_every_module_a_trial_loads_is_in_its_identity(originals):
    """So that a new module cannot be forgotten: what the first trial of each kind loaded must be found by reading the imports."""
    from faultlab.core.digests import LoadedSources
    from faultlab.lab import worker
    _, first, _, _ = originals
    lab = set(worker._lab_code())
    known = lab | set(worker._part("faultlab.adapters.reference")) | set(worker._part("faultlab.packs.orders.pack")) \
        | set(worker._part("faultlab.referee.legacy")) | set(worker._part("faultlab.referee.oracle.orders"))
    others = set(worker._part("faultlab.referee.oracle.bookings"))             # the default oracles are loaded together; one is asked
    missing = {name for name in first["orders"]["loaded"] if name not in known | others}
    assert missing == set()
    assert isinstance(worker.LOADED, LoadedSources)


@pytest.fixture(scope="module")
def changed(tmp_path_factory, originals):
    """Every file changed by one byte, each in its own copy and its own program; a few at a time, because each takes seconds."""
    def one(path):
        root = copy_of_the_package(tmp_path_factory.mktemp("changed"))
        with (root / path).open("ab") as file:
            file.write(b"\n")
        answer = run(root, *EVERYTHING)
        shutil.rmtree(root)
        return path, answer
    with ThreadPoolExecutor(2) as pool:
        return dict(pool.map(one, PARTS))


@pytest.mark.parametrize("path", PARTS)
def test_one_byte_in_one_part_changes_the_identity(originals, changed, path):
    _, first, _, _ = originals
    trials, part = PARTS[path]
    for name, before in first.items():
        after = changed[path][name]
        where = {part for part, digest in after["ran"]["code"]["parts"].items() if digest != before["ran"]["code"]["parts"].get(part)}
        assert (name in trials) == bool(where) == (after["ran"]["code"]["digest"] != before["ran"]["code"]["digest"]), (name, where)
        if name in trials:
            assert after["identity"]["configuration_digest"] != before["identity"]["configuration_digest"]
            assert part is None or part in where, (name, where)


def test_the_orders_checker_counts_although_a_changed_one_never_scores(tmp_path, originals):
    """The pinned digest of the checker is the plan's, so the plan changes too. The copy is changed without being read."""
    _, first, _, _ = originals
    root = copy_of_the_package(tmp_path / "copy")
    with (root / "backend/app/referee/checks.py").open("ab") as file:
        file.write(b"\n")
    after = run(root, ON_ORDERS)["orders"]
    assert after["ran"]["code"]["parts"]["orders_checks"] != first["orders"]["ran"]["code"]["parts"]["orders_checks"]


def test_files_edited_while_a_batch_runs_do_not_change_what_the_record_says(tmp_path, originals):
    """The first trial's agent edits the session, the kernel and the referee, which this program loaded before: nothing changes.

    It also edits a file of the orders checks, which are loaded only when the first trial is scored. That edit did run, so the
    record must show it. It says so with a doubt when the edit came just before the loading.
    """
    _, first, _, _ = originals
    root = copy_of_the_package(tmp_path / "copy")
    edited = ["faultlab/lab/session.py", "faultlab/env/kernel/dispatch.py", "faultlab/referee/legacy.py", "backend/app/contracts/models.py"]
    script = RUN.replace("import faultlab\n", "import faultlab, faultlab.referee.legacy\n" + "faultlab.referee.legacy.LegacyOrdersReferee()\n", 1)
    assert script != RUN
    script = script.replace("answers = {}\n", f"""answers = {{}}
from faultlab.adapters.reference import ReferenceOrdersAdapter as A
act = A.act
async def edits(self, session):
    for path in {edited!r}:
        with open(root + "/" + path, "ab") as file:
            file.write(b"\\n")
    return await act(self, session)
A.act = edits
""", 1)
    (tmp_path / "out").mkdir()
    cases = [["one", *ON_ORDERS[1:]], ["two", *ON_ORDERS[1:]]]
    done = subprocess.run([sys.executable, "-c", script, str(root), str(tmp_path / "out"), json.dumps(cases)], text=True, capture_output=True,
                          cwd=root, env={**os.environ, "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1"}, timeout=300)
    assert done.returncode == 0, done.stderr[-2000:]
    answers = json.loads((tmp_path / "out" / "answers.json").read_text())
    assert (root / edited[0]).read_bytes().endswith(b"\n\n\n")
    for answer in answers.values():
        assert answer["task"] == "COMPLETED"
        parts, before = answer["ran"]["code"]["parts"], first["orders"]["ran"]["code"]["parts"]
        changed = {name for name in parts if parts[name] != before[name]}
        doubts = answer["ran"]["code"]["not_certain"]                     # none when the edit was well before the loading
        assert changed == {"orders_checks"} and doubts in ([], ["contracts/models.py"])
        assert ("CODE_NOT_CERTAIN: contracts/models.py" in answer["notes"]) == bool(doubts)
