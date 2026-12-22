"""The packaging rules that can be tested offline, without building anything.

``scripts/check_install.sh`` builds and installs the real wheels. These tests hold what it relies on: the task
fingerprints, the version pin, the files the build copies, the private loading of the orders checks beside a foreign
``app`` package, and that the wheel check reports each thing it is there to catch.
"""

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

import pytest

import effectsafe
import faultlab
from faultlab.packs import load_packs
from faultlab.referee import legacy

ROOT = Path(__file__).resolve().parents[3]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
EFFECTSAFE = tomllib.loads((ROOT / "effectsafe/pyproject.toml").read_text())
COPIED = PROJECT["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]

_spec = importlib.util.spec_from_file_location("check_wheels", ROOT / "packaging/check_wheels.py")
check_wheels = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_wheels)


def test_the_task_fingerprints_are_the_released_ones():
    assert {pack.pack_id: pack.digest() for pack in load_packs()} == json.loads((ROOT / "packaging/expected_digests.json").read_text())


def test_faultlab_pins_the_effectsafe_beside_it_and_names_no_email():
    assert f"effectsafe=={effectsafe.__version__}" in PROJECT["project"]["dependencies"]
    assert re.fullmatch(r"\d+\.\d+\.\d+(a\d+|\.dev\d+)?", faultlab.__version__)
    for project in (PROJECT["project"], EFFECTSAFE["project"]):
        assert project["license"] == "Apache-2.0" and project["requires-python"] == ">=3.12"
        assert all(set(author) == {"name"} for author in project["authors"]) and "maintainers" not in project


def test_the_build_copies_exactly_three_files_from_the_backend():
    assert {source: target for source, target in COPIED.items() if source.startswith("backend/")} == {
        source: target for target, source in check_wheels.COPIES.items()}


def test_the_root_pyproject_holds_no_pytest_settings():
    assert "pytest" not in PROJECT["tool"]           # backend/pytest.ini and taskpacks/pytest.ini stay in charge


def test_the_repository_scores_with_its_own_single_copy():
    assert importlib.util.find_spec(legacy.PACKAGED) is None
    models, checks = legacy._legacy()
    assert (models.__name__, checks.__name__) == ("app.contracts.models", "app.referee.checks")


@pytest.fixture
def installed(tmp_path):
    """The files an install would have, copied to where the build puts them, beside a user's own ``app`` package."""
    site, project = tmp_path / "site", tmp_path / "project"
    for package in ("faultlab", "effectsafe", "taskpacks"):
        shutil.copytree(ROOT / package, site / package, ignore=shutil.ignore_patterns("__pycache__", "tests", "research"))
    for source, target in COPIED.items():
        (site / target).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / source, site / target)
    for name in ("contracts/models.py", "referee/checks.py"):
        path = project / "app" / name
        path.parent.mkdir(parents=True)
        (path.parent / "__init__.py").write_text("")
        path.write_text("raise RuntimeError('the user app was imported')\n")
    (project / "app/__init__.py").write_text("OWNER = 'the user'\n")
    return site, project


SCORE = """
import sys
sys.path[:0] = [{site!r}, {project!r}]
import app, asyncio, json
from faultlab.adapters import load_adapter
from faultlab.core import Caps
from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash
from faultlab.lab import TrialStore, TrialWorker
from faultlab.packs import load_pack
from faultlab.referee.legacy import LegacyOrdersReferee
adapter, pack = load_adapter("reference-orders"), load_pack("orders.upgrade_then_confirm/v1")
plan = pack.plan("dev-1", agent=adapter.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="faultlab/v2",
                 caps=Caps(model_calls=8, http_attempts=18))
with TrialStore({store!r}) as store:
    worker = TrialWorker(store=store, referee=LegacyOrdersReferee())
    envelope = asyncio.run(worker.run(plan, TrialAttempt(attempt_id="t", plan_hash=plan_hash(plan), lifecycle="READY"), adapter))
print(json.dumps({{"task": envelope.outcome.task, "passed": sum(f.result == "PASS" for f in envelope.outcome.findings),
                  "notes": envelope.source.notes, "app": [sys.modules["app"] is app, app.OWNER, sorted(vars(app))],
                  "used": [name for name in sys.modules if name.startswith("app.")]}}))
"""


def _score(installed, tmp_path):
    site, project = installed
    script = SCORE.format(site=str(site), project=str(project), store=str(tmp_path / "trials.sqlite3"))
    done = subprocess.run([sys.executable, "-I", "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def test_the_copied_checks_score_beside_a_foreign_app_and_leave_it_alone(installed, tmp_path):
    result = _score(installed, tmp_path)
    assert (result["task"], result["passed"]) == ("COMPLETED", 8), result["notes"]
    assert result["app"][:2] == [True, "the user"] and not {"contracts", "referee"} & set(result["app"][2])
    assert result["used"] == []


@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_a_damaged_copy_leaves_the_trial_unscored_and_never_uses_the_foreign_app(installed, tmp_path, damage):
    checker = installed[0] / "faultlab/referee/_orders_checks/referee/checks.py"
    if damage == "changed":
        with checker.open("ab") as handle:
            handle.write(b"\n")
    else:
        checker.unlink()
    result = _score(installed, tmp_path)
    assert result["task"] is None and any(note.startswith("REFEREE_FAILED:IntegrityError") for note in result["notes"])
    assert result["used"] == []


def _wheel():
    """A good ``faultlab`` wheel as path -> bytes, made from the repository's own files."""
    files = {target: (ROOT / source).read_bytes() for source, target in COPIED.items()}
    for path in ("faultlab/__init__.py", "faultlab/packs/orders/pack.py", "faultlab/packs/bookings/pack.py",
                 "taskpacks/bookings_move_with_hold/checks.py"):
        files[path] = (ROOT / path).read_bytes()
    info = f"faultlab-{faultlab.__version__}.dist-info"
    files[f"{info}/licenses/LICENSE"] = (ROOT / "LICENSE").read_bytes()
    files[f"{info}/METADATA"] = "\n".join([
        "Metadata-Version: 2.4", "Name: faultlab", f"Version: {faultlab.__version__}", "License-Expression: Apache-2.0",
        "License-File: LICENSE", "Requires-Python: >=3.12", "Project-URL: Homepage, https://github.com/ShreeBohara/faultlab",
        f"Requires-Dist: effectsafe=={effectsafe.__version__}", "", ""]).encode()
    return files, info


def _problems(files):
    return check_wheels.check_wheel("faultlab", files) + check_wheels.check_faultlab(files, effectsafe.__version__)


def test_the_wheel_check_accepts_a_good_wheel():
    assert _problems(_wheel()[0]) == []


@pytest.mark.parametrize("path, words", [
    ("app/__init__.py", "unexpected top-level app"), ("faultlab/research/cli.py", "must not ship"),
    ("taskpacks/bookings_move_with_hold/tests/test_world.py", "must not ship"), ("faultlab/.env", "must not ship"),
    ("artifacts/x.json", "unexpected top-level artifacts"), ("faultlab/notes.md", "unexpected file")])
def test_the_wheel_check_reports_a_file_that_must_not_ship(path, words):
    files, _ = _wheel()
    assert any(words in problem for problem in _problems({**files, path: b""}))


@pytest.mark.parametrize("path, words", [
    (check_wheels.PRIVATE + "referee/checks.py", "is not the pinned"),
    (check_wheels.PRIVATE + "contracts/models.py", "not a byte-for-byte copy"),
    ("taskpacks/bookings_move_with_hold/checks.py", "is not the pinned")])
def test_the_wheel_check_reports_one_changed_byte(path, words):
    files, _ = _wheel()
    assert any(words in problem for problem in _problems({**files, path: files[path] + b"\n"}))


@pytest.mark.parametrize("old, new, words", [
    ("effectsafe==", "effectsafe>=", "exactly"), ("Apache-2.0", "MIT", "License-Expression"),
    ("Name: faultlab", "Name: faultlab\nAuthor-email: someone@example.org", "email"),
    ("Name: faultlab", "Name: faultlab\nSummary: sk-ant-" + "a" * 24, "credential")])
def test_the_wheel_check_reports_wrong_metadata(old, new, words):
    files, info = _wheel()
    metadata = files[f"{info}/METADATA"].decode().replace(old, new, 1).encode()
    assert any(words in problem for problem in _problems({**files, f"{info}/METADATA": metadata}))


def test_the_archive_check_allows_the_three_backend_files_only():
    three = list(check_wheels.COPIES.values())
    assert check_wheels.check_archive("faultlab", three) == []
    assert len(check_wheels.check_archive("faultlab", [*three[1:], "backend/app/config.py", ".env"])) == 3
