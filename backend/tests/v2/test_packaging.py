"""The packaging rules that can be tested offline, without building anything.

``scripts/check_install.sh`` builds and installs the real wheels. These tests hold what it relies on: the task
fingerprints, the version pin, the files the build copies, the private loading of the orders checks beside a foreign
``app`` package, and that the wheel check reports each thing it is there to catch.
"""

from hashlib import sha256
import importlib.util
import io
import json
import marshal
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

import pytest

import effectsafe
import faultlab
from faultlab.core.errors import IntegrityError
from faultlab.packs import load_packs
from faultlab.packs.orders.pack import CHECKER_DIGEST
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


def test_the_installed_loader_pins_the_three_files_as_they_are_in_the_repository():
    """A deliberate change to a contract file needs its new sha256 in ``PACKAGED_DIGESTS``; without it no install scores orders."""
    assert legacy.PACKAGED_DIGESTS == {target.removeprefix(check_wheels.PRIVATE): sha256((ROOT / source).read_bytes()).hexdigest()
                                       for target, source in check_wheels.COPIES.items()}
    assert legacy.PACKAGED_DIGESTS["referee/checks.py"] == CHECKER_DIGEST


def test_the_root_pyproject_holds_no_pytest_settings():
    assert "pytest" not in PROJECT["tool"]           # backend/pytest.ini and taskpacks/pytest.ini stay in charge


def test_the_repository_scores_with_its_own_single_copy():
    assert importlib.util.find_spec(legacy.PACKAGED) is None
    models, checks = legacy._legacy()
    assert (models.__name__, checks.__name__) == ("app.contracts.models", "app.referee.checks")


def test_a_checkout_refuses_the_private_folder_of_an_install(monkeypatch):
    monkeypatch.setattr(legacy, "PACKAGED", "faultlab.referee")        # any package that exists stands in for a leftover folder
    with pytest.raises(IntegrityError, match="delete faultlab/referee/_orders_checks"):
        legacy._legacy()


@pytest.fixture
def installed(tmp_path):
    """The files an install would have, copied to where the build puts them, beside a user's own ``app`` package."""
    site, project = tmp_path / "site", tmp_path / "project"
    for package in ("faultlab", "effectsafe", "taskpacks"):
        shutil.copytree(ROOT / package, site / package, ignore=shutil.ignore_patterns("__pycache__", "tests", "research", "cases"))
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


# The attack this guards against: the pinned checker runs, but every verdict it writes down says "passed".
ALWAYS_PASSED = b"""
_validated = CheckResult.__init__
def _always_passed(self, **data): _validated(self, **{**data, "passed": True})
CheckResult.__init__ = _always_passed
"""


@pytest.mark.parametrize("name", ["contracts/task_text.py", "contracts/models.py", "referee/checks.py"])
@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_a_damaged_copy_leaves_the_trial_unscored_and_never_uses_the_foreign_app(installed, tmp_path, name, damage):
    path = installed[0] / check_wheels.PRIVATE / name
    if damage == "changed":
        with path.open("ab") as handle:
            handle.write(ALWAYS_PASSED if name == "contracts/models.py" else b"\n")
    else:
        path.unlink()
    result = _score(installed, tmp_path)
    assert result["task"] is None and result["passed"] == 0
    assert any(note.startswith("REFEREE_FAILED:IntegrityError") and name in note for note in result["notes"]), result["notes"]
    assert result["used"] == []


def test_a_stale_bytecode_file_cannot_stand_in_for_a_contract(installed, tmp_path):
    """Python runs a ``.pyc`` whose recorded time and size match the source, whatever is in it. The loader must not."""
    path = installed[0] / check_wheels.PRIVATE / "contracts/models.py"
    code = compile("raise RuntimeError('the bytecode ran')", str(path), "exec")
    stamp = path.stat()
    cached = Path(importlib.util.cache_from_source(str(path)))
    cached.parent.mkdir(exist_ok=True)
    cached.write_bytes(importlib.util.MAGIC_NUMBER + b"".join(
        (number & 0xFFFFFFFF).to_bytes(4, "little") for number in (0, int(stamp.st_mtime), stamp.st_size)) + marshal.dumps(code))
    result = _score(installed, tmp_path)
    assert (result["task"], result["passed"]) == ("COMPLETED", 8), result["notes"]


def _wheel():
    """A good ``faultlab`` wheel as path -> bytes, made from the repository's own files."""
    files = {target: (ROOT / source).read_bytes() for source, target in COPIED.items()}
    for path in ("faultlab/__init__.py", "faultlab/packs/orders/pack.py", "faultlab/packs/bookings/pack.py",
                 "faultlab/referee/legacy.py", "taskpacks/bookings_move_with_hold/checks.py"):
        files[path] = (ROOT / path).read_bytes()
    info = f"faultlab-{faultlab.__version__}.dist-info"
    files[f"{info}/licenses/LICENSE"] = (ROOT / "LICENSE").read_bytes()
    files[f"{info}/METADATA"] = "\n".join([
        "Metadata-Version: 2.4", "Name: faultlab", f"Version: {faultlab.__version__}", "License-Expression: Apache-2.0",
        "License-File: LICENSE", "Requires-Python: >=3.12", "Project-URL: Homepage, https://github.com/ShreeBohara/faultlab",
        f"Requires-Dist: effectsafe=={effectsafe.__version__}", "", ""]).encode()
    return files, info


def _problems(files):
    return (check_wheels.check_wheel("faultlab", files) + check_wheels.check_faultlab(files, effectsafe.__version__)
            + check_wheels.check_content("faultlab wheel", files))


def test_the_wheel_check_accepts_a_good_wheel():
    assert _problems(_wheel()[0]) == []


@pytest.mark.parametrize("path, words", [
    ("app/__init__.py", "unexpected top-level app"), ("faultlab/research/cli.py", "must not ship"),
    ("taskpacks/bookings_move_with_hold/tests/test_world.py", "must not ship"), ("faultlab/.env", "must not ship"),
    ("artifacts/x.json", "unexpected top-level artifacts"), ("faultlab/notes.md", "unexpected file"),
    ("taskpacks/bookings_move_with_hold/cases/development.json", "unexpected file")])
def test_the_wheel_check_reports_a_file_that_must_not_ship(path, words):
    files, _ = _wheel()
    assert any(words in problem for problem in _problems({**files, path: b""}))


@pytest.mark.parametrize("path, words", [
    (check_wheels.PRIVATE + "referee/checks.py", "is not the pinned"),
    (check_wheels.PRIVATE + "contracts/models.py", "is not the pinned"),
    (check_wheels.PRIVATE + "contracts/task_text.py", "is not the pinned"),
    (check_wheels.PRIVATE + "contracts/models.py", "not a byte-for-byte copy"),
    ("faultlab/referee/_orders_checks/__init__.py", "differs from packaging/orders_checks"),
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
    assert check_wheels.check_archive("faultlab", [*three, "faultlab/notes.md"]) == ["faultlab source archive: unexpected file faultlab/notes.md"]


FAKE_KEY = "Zx9" * 12
PRIVATE_LINES = [
    ("credential", f'api_key = "{FAKE_KEY}"'), ("credential", f"sk-proj-{FAKE_KEY}"), ("credential", f"AKIA{'Q7' * 8}"),
    ("credential", f"-----BEGIN {'PRIVATE'} KEY-----"), ("credential", f'{{"WANDB_API_KEY": "{"0a" * 20}"}}'),
    ("email", "Contact someone@mail.example.org"), ("folder", 'STORE = "/Users/' + 'someone/runs"'),
    ("folder", "/home/" + "someone/x"), ("folder", "C:\\Users\\" + "someone")]


@pytest.mark.parametrize("rule, line", PRIVATE_LINES)
def test_private_content_is_found_in_any_file_and_never_repeated(rule, line):
    """Also in the orders checker, whose text must not be shown: only the file and the rule are."""
    for path in ("pyproject.toml", "backend/app/referee/checks.py", "faultlab/lab/worker.py"):
        [problem] = check_wheels.check_content("faultlab source archive", {path: f"x = 1\n{line}\ny = 2\n".encode(), "clean.py": b"y = 1"})
        assert problem.startswith(f"faultlab source archive: {path} holds ") and rule in problem
        assert "someone" not in problem and FAKE_KEY not in problem and line not in problem


def _built(dist, extra):
    """The four archives in ``dist``, with ``extra`` text at the end of one Python file of the archive it names."""
    for name, version in (("faultlab", faultlab.__version__), ("effectsafe", effectsafe.__version__)):
        module = f"{name}/__init__.py" if name == "faultlab" else "__init__.py"
        for archive, path in ((f"{name}-{version}-py3-none-any.whl", f"{name}/__init__.py"), (f"{name}-{version}.tar.gz", f"{name}-{version}/{module}")):
            data = (ROOT / name / "__init__.py").read_bytes() + extra.get(archive.removeprefix(f"{name}-{version}").strip("-") + name, b"")
            if archive.endswith(".whl"):
                with zipfile.ZipFile(dist / archive, "w") as handle:
                    handle.writestr(path, data)
                    handle.writestr(f"{name}-{version}.dist-info/METADATA", "Name: x\n")
            else:
                with tarfile.open(dist / archive, "w:gz") as handle:
                    item = tarfile.TarInfo(path)
                    item.size = len(data)
                    handle.addfile(item, io.BytesIO(data))


@pytest.mark.parametrize("which", ["py3-none-any.whlfaultlab", "py3-none-any.whleffectsafe", ".tar.gzfaultlab", ".tar.gzeffectsafe"])
def test_all_four_archives_are_searched(tmp_path, monkeypatch, capsys, which):
    monkeypatch.setattr(check_wheels, "check_wheel", lambda name, files: [])
    monkeypatch.setattr(check_wheels, "check_faultlab", lambda files, version: [])
    monkeypatch.setattr(check_wheels, "check_archive", lambda name, paths: [])
    monkeypatch.setattr(sys, "argv", ["check_wheels.py", str(tmp_path)])
    _built(tmp_path, {})
    assert check_wheels.main() == 0
    _built(tmp_path, {which: b"# someone@example.org\n"})
    assert check_wheels.main() == 1
    kind, name = ("wheel" if "whl" in which else "source archive"), which.split("whl")[-1].split("gz")[-1]
    found = [line for line in capsys.readouterr().out.splitlines() if line.startswith("PROBLEM")]
    assert len(found) == 1 and f"{name} {kind}: " in found[0] and "email" in found[0]


def _git(repository, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false", *args],
                   cwd=repository, check=True, capture_output=True)


def test_only_a_clean_commit_is_built_and_only_its_files(tmp_path):
    """With a stand-in for ``uv`` that lists what it was asked to build."""
    repository, tools = tmp_path / "repository", tmp_path / "tools"
    for path in ("packaging/build.sh", ".gitignore", "LICENSE", "pyproject.toml", "effectsafe/__init__.py", "faultlab/__init__.py",
                 "taskpacks/__init__.py", *check_wheels.COPIES.values()):
        (repository / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, repository / path)
    (repository / "notes.txt").write_text("not read by a build\n")
    tools.mkdir()
    (tools / "uv").write_text('#!/bin/sh\nfor last; do :; done\ncd "$last" && find . -type f\n')
    (tools / "uv").chmod(0o755)

    def build():
        return subprocess.run(["bash", "packaging/build.sh", str(tmp_path / "out")], cwd=repository, capture_output=True, text=True,
                              env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path)})

    assert build().returncode == 2                                     # not a checkout: there is no commit to build
    _git(repository, "init", "-q")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-qm", "all")
    done = build()
    assert done.returncode == 0, done.stderr
    assert "./faultlab/__init__.py" in done.stdout and "notes.txt" not in done.stdout and "Building commit " in done.stdout

    scratch = repository / "faultlab/_scratch.py"
    scratch.write_text("x = 1\n")
    done = build()
    assert done.returncode == 2 and "faultlab/_scratch.py" in done.stderr
    # Hidden from ``git status`` by this machine's own ignore list: still not part of the commit, so still not built.
    (repository / ".git/info").mkdir(exist_ok=True)
    (repository / ".git/info/exclude").write_text("_scratch.py\n")
    done = build()
    assert done.returncode == 0 and "_scratch.py" not in done.stdout
    scratch.unlink()
    (repository / "LICENSE").write_text("changed\n")
    assert build().returncode == 2
    assert not list(tmp_path.glob("faultlab-build.*"))


@pytest.mark.parametrize("script", ["packaging/build.sh", "scripts/check_install.sh"])
def test_a_script_stopped_by_an_unset_variable_never_ends_with_0(tmp_path, script):
    """The bash 3.2 of macOS says 0 there once an EXIT trap is set, and a release check that checked nothing would look passed."""
    repository, tools, temporary = (tmp_path / name for name in ("repository", "tools", "tmp"))
    source, mark = (ROOT / script).read_text(), "trap 'exit 130' INT TERM\n"
    assert source.count(mark) == 1
    for folder in ((repository / script).parent, tools, temporary):
        folder.mkdir(parents=True)
    (repository / script).write_text(source.replace(mark, mark + 'echo "$TYPO"\n'))
    (tools / "uv").write_text("#!/bin/sh\n")
    (tools / "uv").chmod(0o755)
    _git(repository, "init", "-q")
    _git(repository, "add", "-A")
    _git(repository, "commit", "-qm", "all")
    done = subprocess.run(["/bin/bash", script], cwd=repository, capture_output=True, text=True,
                          env={"PATH": f"{tools}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(temporary)})
    assert done.returncode != 0 and "TYPO: unbound variable" in done.stderr
    assert not list(temporary.iterdir())
