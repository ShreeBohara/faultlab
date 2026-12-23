"""Loading a user's agent: the file they name, its neighbours, its identity, and a clear message when it cannot work."""
import functools
from hashlib import sha256
import importlib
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


TOP = """
    from faultlab_test_tools import NAME
    def agent(task): return NAME
"""
INSIDE = """
    def agent(task):
        from faultlab_test_tools import NAME
        return NAME
"""
BY_NAME = """
    import importlib
    def agent(task): return importlib.import_module("faultlab_test_tools").NAME
"""
HELPER = """
    from faultlab_test_helper_{folder} import NAME
    def agent(task): return NAME
"""
PACKAGE = """
    def agent(task):
        from faultlab_test_kit import answer
        return answer()
"""


def two_versions(tmp_path, code):
    """Two folders with the same file names; only the helpers' content differs."""
    agents = []
    for folder in ("a", "b"):
        here = tmp_path / folder
        write(here, "faultlab_test_tools.py", f"NAME = {folder!r}\n")
        write(here, f"faultlab_test_helper_{folder}.py", "from faultlab_test_tools import NAME\n")
        write(here / "faultlab_test_kit", "__init__.py", "def answer():\n    from .deep import NAME\n    return NAME\n")
        write(here / "faultlab_test_kit", "deep.py", "from faultlab_test_tools import NAME\n")
        agents.append(write(here, "my_agent.py", code.replace("{folder}", folder)))
    return agents


@pytest.mark.parametrize("code", [TOP, INSIDE, BY_NAME, HELPER, PACKAGE])
@pytest.mark.parametrize("used_first", [True, False])
def test_same_named_helpers_of_two_agents_are_refused_not_mixed_up(tmp_path, code, used_first):
    one, two = two_versions(tmp_path, code)
    first = load_agent(f"{one}:agent")
    if used_first:
        assert first.function(None) == "a"
    with pytest.raises(AgentLoadError) as caught:
        load_agent(f"{two}:agent")
    words = str(caught.value)
    assert str(tmp_path / "a" / "faultlab_test_tools.py") in words and str(tmp_path / "b" / "faultlab_test_tools.py") in words
    assert "two separate commands" in words and "rename one" in words
    assert first.function(None) == "a"


def test_a_helper_with_the_same_content_is_shared(tmp_path):
    agents = [write(tmp_path / folder, "my_agent.py", INSIDE + f"    # {folder}\n") for folder in "ab"]
    for folder in "ab":
        write(tmp_path / folder, "faultlab_test_tools.py", "NAME = 'same'\n")
    assert [load_agent(f"{path}:agent").function(None) for path in agents] == ["same", "same"]


def test_a_shared_helper_that_reads_files_beside_it_is_refused(tmp_path):
    agents = []
    for folder in "ab":
        write(tmp_path / folder, "prompt.txt", folder)
        write(tmp_path / folder, "faultlab_test_tools.py", "from pathlib import Path\nNAME = (Path(__file__).parent / 'prompt.txt').read_text()\n")
        agents.append(write(tmp_path / folder, "my_agent.py", TOP))
    assert load_agent(f"{agents[0]}:agent").function(None) == "a"
    with pytest.raises(AgentLoadError, match="two separate commands"):
        load_agent(f"{agents[1]}:agent")


def test_files_the_agent_never_imports_change_nothing(tmp_path):
    """Such as a conftest.py or a test file: inside pytest, modules with these names are loaded already."""
    adapters = []
    for folder in "ab":
        for name in ("conftest.py", "test_own_agent_loading.py", "pytest.py", "faultlab_test_unused.py"):
            write(tmp_path / folder, name, f"raise RuntimeError({folder!r})\n")
        adapters.append(load_agent(f"{write(tmp_path / folder, 'my_agent.py', SIMPLE)}:agent"))
    assert "conftest" in sys.modules and adapters[0].manifest() == adapters[1].manifest()


@pytest.mark.parametrize("a_has,b_has", [(True, False), (False, True)])
def test_an_agent_never_gets_a_file_that_only_the_other_agent_has(tmp_path, a_has, b_has):
    """The first agent imports it only later, when the second one's folder is open to imports too."""
    guarded = """
        def agent(task):
            try:
                import faultlab_test_extra
            except ImportError:
                return "none"
            return faultlab_test_extra.NAME
    """
    agents = []
    for folder, has in (("a", a_has), ("b", b_has)):
        if has:
            write(tmp_path / folder, "faultlab_test_extra.py", f"NAME = {folder!r}\n")
        agents.append(write(tmp_path / folder, "my_agent.py", guarded))
    first = load_agent(f"{agents[0]}:agent")
    with pytest.raises(AgentLoadError, match="faultlab_test_extra"):
        load_agent(f"{agents[1]}:agent")
    assert first.function(None) == ("a" if a_has else "none")


def test_a_later_agents_unused_file_does_not_replace_a_helper(tmp_path):
    write(tmp_path / "a", "faultlab_test_tools.py", "NAME = 'a'\n")
    first = load_agent(f"{write(tmp_path / 'a', 'my_agent.py', INSIDE)}:agent")
    write(tmp_path / "b", "faultlab_test_tools.py", "NAME = 'b'\n")
    load_agent(f"{write(tmp_path / 'b', 'my_agent.py', SIMPLE)}:agent")
    assert first.function(None) == "a"


def test_the_helpers_belong_to_the_agents_identity(tmp_path):
    def identity(folder, code, **files):
        for name, text in files.items():
            write(tmp_path / folder, f"faultlab_test_{name}.py", text)
        loaded = subprocess.run([sys.executable, "-c", "import sys; from faultlab.agents import load_agent; "
                                 "print(load_agent(sys.argv[1]).manifest().model_dump_json())", f"{write(tmp_path / folder, 'my_agent.py', code)}:agent"],
                                capture_output=True, text=True, env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"}, timeout=60)
        assert loaded.returncode == 0, loaded.stderr
        assert str(tmp_path) not in loaded.stdout
        return loaded.stdout
    same = identity("a", INSIDE, tools="NAME = 1\n")
    assert identity("b", INSIDE, tools="NAME = 1\n", unused="X = 1\n") == same
    assert identity("b", INSIDE, tools="NAME = 2\n") != same


def test_a_helper_edited_between_two_loads_is_said_not_ignored(tmp_path):
    path = write(tmp_path, "my_agent.py", INSIDE)
    write(tmp_path, "faultlab_test_tools.py", "NAME = 'old'\n")
    first = load_agent(f"{path}:agent")
    write(tmp_path, "faultlab_test_tools.py", "NAME = 'new'\n")
    assert first.function(None) == "old"                                       # what was recorded is what runs
    with pytest.raises(AgentLoadError, match="changed since"):
        load_agent(f"{path}:agent")


def test_an_agent_can_be_mended_and_loaded_again(tmp_path):
    path = write(tmp_path, "my_agent.py", "import faultlab_test_tools\n1 / 0\n")
    write(tmp_path, "faultlab_test_tools.py", "NAME = 'old'\n")
    with pytest.raises(AgentLoadError, match="ZeroDivisionError"):
        load_agent(f"{path}:agent")
    write(tmp_path, "my_agent.py", TOP)
    write(tmp_path, "faultlab_test_tools.py", "NAME = 'new'\n")
    assert load_agent(f"{path}:agent").function(None) == "new"


def test_a_helper_named_like_a_module_of_python_is_refused(tmp_path):
    write(tmp_path, "json.py", "X = 1\n")
    path = write(tmp_path, "my_agent.py", "import json\n" + "def agent(task): return json.X\n")
    with pytest.raises(AgentLoadError, match="Rename your file"):
        load_agent(f"{path}:agent")


def test_a_wrong_function_name_leaves_nothing_behind(tmp_path):
    write(tmp_path, "faultlab_test_tools.py", "NAME = 'a'\n")
    path = write(tmp_path, "my_agent.py", TOP)
    before = list(sys.path), list(sys.meta_path), set(sys.modules)
    with pytest.raises(AgentLoadError, match="It has: agent"):
        load_agent(f"{path}:agnet")
    assert (list(sys.path), list(sys.meta_path), set(sys.modules)) == before


def test_a_function_brings_its_helpers_into_its_identity_too(tmp_path, monkeypatch):
    package = tmp_path / "faultlab_test_package"
    write(package, "__init__.py", "")
    write(package, "agent.py", "from .words import WORD\nfrom faultlab_test_package.more import MORE\ndef agent(task): return WORD + MORE\n")
    write(package, "more.py", "MORE = '!'\n")
    write(package, "words.py", "WORD = 'one'\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    from faultlab_test_package.agent import agent
    adapter = load_agent(agent)
    assert sorted(adapter.own_files) == ["faultlab_test_package", "faultlab_test_package.more", "faultlab_test_package.words"]
    assert adapter.function(None) == "one!"


# -- a function: its helpers are the files Python finds, wherever they lie ------------------------------------------------------------

def digest_of(path):
    return sha256(path.read_bytes()).hexdigest()


def imported(*folders, module="faultlab_test_agent"):
    """The agent of ``module``, imported as a test would, with ``folders`` first on Python's search path."""
    sys.path[:0] = [str(folder) for folder in folders]
    importlib.invalidate_caches()
    return importlib.import_module(module).agent


@pytest.mark.parametrize("code", [TOP, INSIDE, BY_NAME])
def test_a_functions_identity_names_the_helper_that_python_runs(tmp_path, code):
    """As in a project with src/ and tests/, where both have a file of that name and tests/ comes first."""
    write(tmp_path / "src", "faultlab_test_agent.py", code)
    beside = write(tmp_path / "src", "faultlab_test_tools.py", "NAME = 'beside the agent'\n")
    first = write(tmp_path / "tests", "faultlab_test_tools.py", "NAME = 'first on the path'\n")
    adapter = load_agent(imported(tmp_path / "tests", tmp_path / "src"))
    assert adapter.function(None) == "first on the path" and digest_of(beside) != digest_of(first)
    assert adapter.own_files == {"faultlab_test_tools": digest_of(first)}


def test_two_functions_in_two_folders_may_use_the_same_helper(tmp_path):
    write(tmp_path / "src", "faultlab_test_tools.py", "NAME = 'src'\n")
    write(tmp_path / "src", "faultlab_test_agent.py", INSIDE)
    write(tmp_path / "tests", "faultlab_test_other.py", INSIDE)
    one = load_agent(imported(tmp_path / "tests", tmp_path / "src", module="faultlab_test_other"))
    two = load_agent(imported())
    assert one.function(None) == two.function(None) == "src" and one.own_files == two.own_files != {}


def test_code_in_another_folder_belongs_to_a_functions_identity(tmp_path):
    """An agent in tests/ that only calls the project in src/; each identity from a program of its own."""
    write(tmp_path / "tests", "faultlab_test_agent.py", "from faultlab_test_project.core import run\ndef agent(task): return run()\n")
    write(tmp_path / "src" / "faultlab_test_project", "__init__.py", "")
    write(tmp_path / "src" / "faultlab_test_project", "core.py", "import json, pytest, faultlab.core\nfrom . import deep\ndef run(): return deep.X\n")

    def identity(value):
        write(tmp_path / "src" / "faultlab_test_project", "deep.py", f"X = {value}\n")
        done = subprocess.run([sys.executable, "-c", "from faultlab.agents import load_agent; from faultlab_test_agent import agent; a = load_agent(agent); "
                               "print(sorted(a.own_files)); print(a.manifest().model_dump_json())"], capture_output=True, text=True, timeout=60,
                              env={"PYTHONPATH": f"{ROOT}:{tmp_path / 'tests'}:{tmp_path / 'src'}", "PATH": "/usr/bin:/bin"})
        assert done.returncode == 0, done.stderr
        assert str(tmp_path) not in done.stdout
        return done.stdout.splitlines()
    names, first = identity(1)
    assert names == "['faultlab_test_project', 'faultlab_test_project.core', 'faultlab_test_project.deep']"
    assert identity(1) == [names, first] and identity(2)[1] != first


def test_naming_a_functions_helpers_runs_none_of_them(tmp_path):
    write(tmp_path / "faultlab_test_kit", "__init__.py", "raise RuntimeError('this ran')\n")
    write(tmp_path / "faultlab_test_kit", "deep.py", "raise RuntimeError('this ran')\n")
    write(tmp_path, "faultlab_test_agent.py", "def agent(task):\n    import faultlab_test_kit.deep\n")
    adapter = load_agent(imported(tmp_path))
    assert sorted(adapter.own_files) == ["faultlab_test_kit", "faultlab_test_kit.deep"] and "faultlab_test_kit" not in sys.modules


def test_an_installed_agent_counts_its_own_package_only(tmp_path):
    site = tmp_path / "site-packages"
    write(site / "faultlab_test_package", "__init__.py", "")
    write(site / "faultlab_test_package", "words.py", "WORD = 'one'\n")
    write(site / "faultlab_test_package", "agent.py", "import faultlab_test_other\nfrom .words import WORD\ndef agent(task): return WORD\n")
    write(site, "faultlab_test_other.py", "")
    adapter = load_agent(imported(site, module="faultlab_test_package.agent"))
    assert sorted(adapter.own_files) == ["faultlab_test_package", "faultlab_test_package.words"]


def test_a_function_never_gets_a_file_of_an_agent_given_by_its_path(tmp_path):
    """Without the first agent in the program, the function would get its own helper, or none."""
    one, two = two_versions(tmp_path, INSIDE)
    load_agent(f"{one}:agent")
    write(tmp_path / "b", "faultlab_test_agent.py", INSIDE)
    with pytest.raises(AgentLoadError, match="two separate commands"):
        load_agent(imported(tmp_path / "b"))
    write(tmp_path / "c", "faultlab_test_third.py", INSIDE)
    with pytest.raises(AgentLoadError, match="two separate commands"):
        del sys.modules["faultlab_test_agent"]
        sys.path.remove(str(tmp_path / "b"))
        load_agent(imported(tmp_path / "c", module="faultlab_test_third"))


# -- helpers whose names the text does not show ------------------------------------------------------------------------------------

PLUGINS = """
    import importlib
    from pathlib import Path
    TOOLS = [importlib.import_module(f"faultlab_test_plug.{file.stem}") for file in (Path(__file__).parent / "faultlab_test_plug").glob("[a-z]*.py")]
    def agent(task): return TOOLS[0].NAME
"""
STAR = """
    from faultlab_test_plug import *
    def agent(task): return search.NAME
"""
ALIAS = """
    from importlib import import_module as load
    NAME = load("faultlab_test_plug.search").NAME
    def agent(task): return NAME
"""


@pytest.mark.parametrize("code", [PLUGINS, STAR, ALIAS])
def test_a_helper_of_another_agent_is_noticed_when_it_was_loaded(tmp_path, code):
    agents = []
    for folder in "ab":
        write(tmp_path / folder / "faultlab_test_plug", "__init__.py", "__all__ = ['search']\n")
        write(tmp_path / folder / "faultlab_test_plug", "search.py", f"NAME = {folder!r}\n")
        agents.append(write(tmp_path / folder, "my_agent.py", code))
    first, before = load_agent(f"{agents[0]}:agent"), None
    before = list(sys.path), list(sys.meta_path), set(sys.modules)
    with pytest.raises(AgentLoadError) as caught:
        load_agent(f"{agents[1]}:agent")
    for folder in "ab":
        assert str(tmp_path / folder / "faultlab_test_plug" / "search.py") in str(caught.value)
    assert "two separate commands" in str(caught.value) and first.function(None) == "a"
    assert (list(sys.path), list(sys.meta_path), set(sys.modules)) == before


def test_the_way_out_fits_who_owns_the_other_file(tmp_path, monkeypatch):
    write(tmp_path / "mine", "faultlab_test_tools.py", "NAME = 'mine'\n")
    monkeypatch.syspath_prepend(str(tmp_path / "mine"))
    importlib.import_module("faultlab_test_tools")
    one, _ = two_versions(tmp_path, INSIDE)
    with pytest.raises(AgentLoadError, match="Rename one of the two files") as caught:
        load_agent(f"{one}:agent")
    assert "two agents" not in str(caught.value) and "commands" not in str(caught.value)


@pytest.mark.parametrize("line", ["from .words import WORD", "from faultlab_test_package.words import WORD"])
def test_a_file_inside_a_package_gets_a_hint(tmp_path, line):
    package = tmp_path / "faultlab_test_package"
    write(package, "__init__.py", "")
    write(package, "words.py", "WORD = 'one'\n")
    path = write(package, "agent.py", f"{line}\ndef agent(task): return WORD\n")
    with pytest.raises(AgentLoadError) as caught:
        load_agent(f"{path}:agent")
    assert "part of the package faultlab_test_package" in str(caught.value)
    assert "from faultlab_test_package.agent import agent" in str(caught.value)
    outside = write(tmp_path, "run_agent.py", "from faultlab_test_package.agent import agent\n")     # what the hint says works
    assert load_agent(f"{outside}:agent").function(None) == "one"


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
