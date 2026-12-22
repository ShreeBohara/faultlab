"""Loading a user's agent: the file they name, its neighbours, its identity, and a clear message when it cannot work."""
import functools
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import sys
import textwrap

import pytest

from faultlab.agents import AgentLoadError, load_agent

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def same_interpreter_afterwards():
    path, finders, modules = list(sys.path), list(sys.meta_path), set(sys.modules)
    yield
    sys.path[:], sys.meta_path[:] = path, finders
    for name in set(sys.modules) - modules:
        del sys.modules[name]


def write(folder, name, text):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(textwrap.dedent(text))
    return folder / name


SIMPLE = """
def agent(task):
    return {}
"""


def test_a_file_and_a_function_name(tmp_path):
    path = write(tmp_path, "my_agent.py", SIMPLE)
    adapter = load_agent(f"{path}:agent")
    manifest, digest = adapter.manifest(), sha256(path.read_bytes()).hexdigest()
    assert manifest.adapter_id == "my_agent.py:agent" and manifest.version == f"sha256:{digest}" and adapter.digest == digest
    assert manifest.settings_digest and manifest.prompt_digest and manifest.model == "not declared"
    assert str(tmp_path) not in manifest.model_dump_json()
    assert load_agent(f"{path}:agent").manifest() == manifest
    assert load_agent(f"{path}:agent", model="some-model").manifest().model == "some-model"


def test_two_different_agents_never_share_an_identity(tmp_path):
    one = write(tmp_path / "a", "my_agent.py", SIMPLE + "\ndef other(task):\n    return {}\n")
    two = write(tmp_path / "b", "my_agent.py", SIMPLE + "\n# one more line\n")
    adapters = [load_agent(f"{one}:agent"), load_agent(f"{one}:other"), load_agent(f"{two}:agent"),
                load_agent(f"{one}:agent", settings={"tone": "short"})]
    assert len({adapter.manifest().model_dump_json() for adapter in adapters}) == 4


@pytest.mark.parametrize("target,words", [
    ("my_agent.py", "Name the file and the function"), (":agent", "Name the file"), ("my_agent.py:", "Name the file"),
    ("my_agent.py:a.b", "Name the file"), ("my_agent.txt:agent", "ending in .py"), ("missing.py:agent", "There is no file"),
    ("folder.py:agent", "cannot be read"), ("good.py:agnet", "no function 'agnet'. It has: agent"), ("good.py:LIMIT", "not a function"),
    ("good.py:Agent", "is a class"), ("good.py:two", "exactly one argument"), ("good.py:steps", "uses yield"),
    ("syntax.py:agent", "syntax.py, line 1 is not valid Python"), ("nulls.py:agent", "not valid Python"),
    ("breaks.py:agent", "failed while it was loading: ZeroDivisionError"), ("exits.py:agent", "failed while it was loading: SystemExit"),
    ("needs.py:agent", "No module named 'not_installed_anywhere'"),
])
def test_what_cannot_work_is_said_clearly(tmp_path, monkeypatch, target, words):
    write(tmp_path, "good.py", """
        LIMIT = 3
        class Agent: pass
        def agent(task): return {}
        def two(task, other): return {}
        def steps(task): yield {}
    """)
    write(tmp_path, "syntax.py", "def agent(task:\n    return {}\n")
    (tmp_path / "nulls.py").write_bytes(b"x = 1\0")
    write(tmp_path, "breaks.py", "1 / 0\n")
    write(tmp_path, "exits.py", "raise SystemExit(2)\n")
    write(tmp_path, "needs.py", "import not_installed_anywhere\n")
    (tmp_path / "folder.py").mkdir()
    monkeypatch.chdir(tmp_path)
    path, modules = list(sys.path), set(sys.modules)
    with pytest.raises(AgentLoadError, match="(?s)" + re.escape(words)) as caught:
        load_agent(target)
    assert isinstance(caught.value, ValueError)
    if "loading" in words:
        assert sys.path == path and set(sys.modules) == modules


def test_a_file_may_import_its_neighbours_also_later(tmp_path):
    write(tmp_path, "faultlab_test_neighbour.py", "VALUE = 1\n")
    write(tmp_path, "faultlab_test_later.py", "VALUE = 2\n")
    path = write(tmp_path, "my_agent.py", """
        from faultlab_test_neighbour import VALUE
        def agent(task):
            import faultlab_test_later
            return {"values": [VALUE, faultlab_test_later.VALUE]}
    """)
    assert load_agent(f"{path}:agent").function(None) == {"values": [1, 2]}


def test_a_file_named_like_an_installed_module_does_not_replace_it(tmp_path):
    path = write(tmp_path, "pydantic_core.py", """
        import pydantic_core
        def agent(task):
            return pydantic_core.__version__
    """)
    import pydantic_core
    del sys.modules["pydantic_core"]                     # so that the import below really has to look for it
    try:
        assert load_agent(f"{path}:agent").function(None) == pydantic_core.__version__
        assert Path(sys.modules["pydantic_core"].__file__).parent != tmp_path
    finally:
        sys.modules["pydantic_core"] = pydantic_core


def test_same_named_neighbours_of_two_agents_are_refused_not_mixed_up(tmp_path):
    agents = []
    for name in ("a", "b"):
        write(tmp_path / name, "faultlab_test_tools.py", f"NAME = {name!r}\n")
        agents.append(write(tmp_path / name, "my_agent.py", "import faultlab_test_tools\ndef agent(task): return faultlab_test_tools.NAME\n"))
    assert load_agent(f"{agents[0]}:agent").function(None) == "a"
    with pytest.raises(AgentLoadError, match="another module named faultlab_test_tools is already loaded"):
        load_agent(f"{agents[1]}:agent")


def named(task):
    return {}


class Callable:
    def __call__(self, task):
        return {}

    def method(self, task):
        return {}


def test_a_python_function_is_named_by_its_own_file():
    adapter = load_agent(named)
    assert adapter.manifest().adapter_id == "test_own_agent_loading.py:named"
    assert adapter.digest == sha256(Path(__file__).read_bytes()).hexdigest()

    def local(task):
        return {}
    first, second = load_agent(lambda task: {}), load_agent(lambda task: 1)
    assert first.adapter_id == second.adapter_id                               # the same line: nothing tells these two apart
    assert load_agent(local).adapter_id.startswith("test_own_agent_loading.py:test_a_python_function_is_named_by_its_own_file.<locals>.local, line ")


def test_a_callable_that_carries_hidden_values_needs_settings():
    def make(value):
        def agent(task):
            return value
        return agent

    def with_default(task, value=[1]):
        return value
    for agent in (make(1), with_default, functools.partial(named), Callable(), Callable().method):
        with pytest.raises(AgentLoadError, match="settings that tell them apart"):
            load_agent(agent)
        one, two = load_agent(agent, settings={"variant": 1}), load_agent(agent, settings={"variant": 2})
        assert one.manifest() != two.manifest()


@pytest.mark.parametrize("agent,words", [(3, "Give a function"), (Callable, "is a class"), (len, "has none"),
                                         (eval("lambda task: {}"), "has none")])
def test_what_has_no_file_or_is_no_function_is_refused(agent, words):
    with pytest.raises(AgentLoadError, match=words):
        load_agent(agent)


@pytest.mark.parametrize("settings", [[1], {"a": object()}, {"a": float("nan")}, {"a": "\ud800"}])
def test_settings_must_be_json(settings):
    with pytest.raises(AgentLoadError, match="JSON object"):
        load_agent(named, settings=settings)


def test_it_runs_without_the_legacy_app(tmp_path):
    """As from an installed package: only ``faultlab``, ``effectsafe`` and ``taskpacks`` can be imported, the backend cannot."""
    package = tmp_path / "site"
    package.mkdir()
    for name in ("faultlab", "effectsafe", "taskpacks"):
        (package / name).symlink_to(ROOT / name)
    script = write(tmp_path, "run.py", f"""
        import asyncio, sys
        class Blocked:
            def find_spec(self, name, path=None, target=None):
                if name.partition(".")[0] in ("app", "backend"):
                    raise ImportError("the legacy app was imported")
        sys.meta_path.insert(0, Blocked())
        from faultlab.agents import load_agent
        from faultlab.core import Caps
        from faultlab.evidence import EnvSpec, TrialAttempt, plan_hash
        from faultlab.lab import TrialStore, TrialWorker
        from faultlab.packs import load_pack
        for number, (pack_id, case, name) in enumerate((("orders.upgrade_then_confirm/v1", "dev-2", "orders"), ("bookings.move_with_hold/v1", "hk-dev-2", "bookings"))):
            agent = load_agent({str(ROOT / 'backend/tests/v2/example_agents')!r} + f"/{{name}}_agent.py:agent")
            plan = load_pack(pack_id).plan(case, agent=agent.manifest(), environment=EnvSpec(kind="simulator"), protocol_version="test", caps=Caps(wall_seconds=20))
            with TrialStore({str(tmp_path)!r} + f"/{{number}}.sqlite3") as store:
                envelope = asyncio.run(TrialWorker(store=store).run(plan, TrialAttempt(attempt_id="trial-1", plan_hash=plan_hash(plan), lifecycle="READY"), agent))
            print(envelope.report.original["overall"], envelope.attempt.terminal_reason)
        print(any(name.partition(".")[0] == "app" for name in sys.modules))
    """)
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, cwd=tmp_path,
                          env={"PYTHONPATH": str(package), "PATH": "/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr
    assert done.stdout.split("\n")[:3] == ["COMPLETED None", "COMPLETED None", "False"]
