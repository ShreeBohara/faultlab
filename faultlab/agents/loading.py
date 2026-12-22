"""Turn ``"my_agent.py:agent"`` or a Python function into an agent the lab can run.

Loading a file runs it. Do it only for a file the user named on their own command line or in their own test, never for a name
that came from a request, a bundle or saved data.
"""

from __future__ import annotations

import ast
import functools
from hashlib import sha256
import importlib.machinery
import inspect
import itertools
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Any, Callable

from faultlab.agents.function_agent import FunctionAgent
from faultlab.core import FaultLabError

_numbers = itertools.count(1)


class AgentLoadError(FaultLabError, ValueError):
    """The agent could not be loaded; the message says why and what to change."""


def load_agent(agent: str | Callable, *, settings: dict | None = None, model: str | None = None) -> FunctionAgent:
    """The adapter for a user's agent, given as ``"path/to/my_agent.py:function"`` or as the function itself.

    ``settings`` is a small JSON object that becomes part of the agent's identity. It is required for a callable that carries
    values its file does not show, such as a closure or a ``functools.partial``. ``model`` names the model for the record.
    """
    settings = _settings(settings)
    if model is not None and (not isinstance(model, str) or not 1 <= len(model) <= 200):
        raise AgentLoadError("model must be a name of 1 to 200 characters")
    if isinstance(agent, str):
        path, name = _split(agent)
        source = _read(path)
        function = _find(_execute(path, source), name, path)
        _check(function, f"{path.name}:{name}")
        return FunctionAgent(function, file_name=path.name, function_name=name, file_sha256=sha256(source).hexdigest(),
                             settings=settings, model=model)
    if not callable(agent):
        raise AgentLoadError(f'Give a function, or a string such as "my_agent.py:agent", not a {type(agent).__name__}')
    _check(agent, getattr(agent, "__qualname__", type(agent).__name__))
    path, name = _origin(agent, settings)
    return FunctionAgent(agent, file_name=path.name, function_name=name, file_sha256=sha256(_read(path)).hexdigest(),
                         settings=settings, model=model)


# -- a file and a function's name ------------------------------------------------------------------------------------

def _split(target: str) -> tuple[Path, str]:
    file, _, name = target.rpartition(":")
    if not file or not name.isidentifier():
        raise AgentLoadError(f'Name the file and the function, as in "my_agent.py:agent", not {target!r}')
    path = Path(file).expanduser()
    if path.suffix != ".py":
        raise AgentLoadError(f"The agent must be in a Python file ending in .py, not {file!r}")
    return path.resolve(), name


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise AgentLoadError(f"There is no file {path}") from None
    except OSError as error:
        raise AgentLoadError(f"{path} cannot be read: {error.strerror}") from None


def _execute(path: Path, source: bytes) -> ModuleType:
    """Run exactly the bytes that were read and hashed, as a module of its own, with the file's folder open to its imports."""
    try:
        tree = ast.parse(source, filename=str(path))
        code = compile(source, str(path), "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as error:         # ValueError: null bytes
        line = f", line {error.lineno}" if getattr(error, "lineno", None) else ""
        raise AgentLoadError(f"{path.name}{line} is not valid Python: {getattr(error, 'msg', None) or error}") from None
    folder = str(path.parent)
    _refuse_mixed_neighbours(tree, path)
    # A private name: the file may be called like an installed module without replacing it.
    module = ModuleType(f"_faultlab_agent_{next(_numbers)}_{path.stem}")
    module.__file__ = str(path)
    added = folder not in sys.path
    if added:
        sys.path.insert(0, folder)
    finder = _InstalledFirst.for_file(path)
    sys.modules[module.__name__] = module
    try:
        exec(code, module.__dict__)
    except (Exception, SystemExit) as error:
        sys.modules.pop(module.__name__, None)
        if added and folder in sys.path:
            sys.path.remove(folder)
        if finder is not None:
            sys.meta_path.remove(finder)
        raise AgentLoadError(f"{path.name} failed while it was loading: {type(error).__name__}: {str(error)[:300]}") from error
    return module


class _InstalledFirst:
    """For an agent file named like an installed module (``openai.py``): ``import openai`` finds the installed one, not the file."""

    def __init__(self, name: str, folder: str):
        self.name, self.folder = name, folder

    @classmethod
    def for_file(cls, path: Path) -> "_InstalledFirst | None":
        finder = cls(path.stem, str(path.parent))
        if any(isinstance(item, cls) and (item.name, item.folder) == (finder.name, finder.folder) for item in sys.meta_path):
            return None
        if path.stem in sys.builtin_module_names or finder.find_spec(path.stem) is None:
            return None
        sys.meta_path.insert(0, finder)
        return finder

    def find_spec(self, name: str, path=None, target=None):
        if path is not None or name != self.name:
            return None
        elsewhere = [entry for entry in sys.path if str(Path(entry or ".").resolve()) != self.folder]
        return importlib.machinery.PathFinder.find_spec(name, elsewhere)


def _refuse_mixed_neighbours(tree: ast.AST, path: Path) -> None:
    """Two agents in two folders may each have a ``tools.py``. Python keeps one module per name, so the second agent would
    silently run with the first one's: say so instead."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.partition(".")[0])
    for name in sorted(names - {path.stem}):
        loaded = sys.modules.get(name)
        if loaded is None or not ((path.parent / f"{name}.py").is_file() or (path.parent / name / "__init__.py").is_file()):
            continue
        origin = getattr(loaded, "__file__", None)
        if origin is None or path.parent not in Path(origin).resolve().parents:
            raise AgentLoadError(f"{path.name} imports {name} from its own folder, but another module named {name} is already loaded"
                                 + (f" ({origin})" if origin else "") + ". Rename one of them, or run the agents separately.")


def _find(module: ModuleType, name: str, path: Path) -> Any:
    try:
        return getattr(module, name)
    except AttributeError:
        there = sorted(key for key, value in vars(module).items()
                       if inspect.isfunction(value) and value.__module__ == module.__name__ and not key.startswith("_"))
        raise AgentLoadError(f"{path.name} has no function {name!r}. " + (f"It has: {', '.join(there)}." if there else "It defines no function.")) from None


# -- a Python function -------------------------------------------------------------------------------------------------

def _origin(agent: Callable, settings: dict | None) -> tuple[Path, str]:
    """The file a callable was written in, and a name that tells it apart from the others in that file."""
    inner = agent
    while isinstance(inner, functools.partial):
        inner = inner.func
    if not (inspect.isroutine(inner)):
        inner = type(inner).__call__
    inner = inspect.unwrap(inspect.unwrap(getattr(inner, "__func__", inner)))
    code = getattr(inner, "__code__", None)
    path = Path(code.co_filename) if code is not None else None
    if path is None or not path.is_file():
        raise AgentLoadError("FaultLab records which file an agent comes from, and this function has none. Put it in a .py file.")
    name = inner.__qualname__
    if code.co_name == "<lambda>" or "<locals>" in name:
        name += f", line {code.co_firstlineno}"
    # The file alone tells the whole story only for what the file itself names, or for a function that carries nothing.
    found: Any = sys.modules.get(getattr(agent, "__module__", None) or "")
    for part in (getattr(agent, "__qualname__", None) or "?").split("."):
        found = getattr(found, part, None)
    plain = inspect.isfunction(agent) and agent is inner and not (agent.__closure__ or agent.__defaults__ or agent.__kwdefaults__)
    if found is not agent and not plain and not settings:
        raise AgentLoadError(f"{name} carries values that its file does not show, so two different agents could look the same. "
                             'Pass settings that tell them apart, for example load_agent(agent, settings={"variant": "a"}).')
    return path.resolve(), name[-150:]


def _settings(settings: Any) -> dict | None:
    if settings is None:
        return None
    try:
        if not isinstance(settings, dict):
            raise TypeError
        copied = json.loads(json.dumps(settings, allow_nan=False))
        json.dumps(copied, ensure_ascii=False).encode("utf-8")
        return copied
    except (TypeError, ValueError, RecursionError):
        raise AgentLoadError("settings must be a small JSON object, such as {\"variant\": \"a\"}") from None


def _check(function: Any, name: str) -> None:
    """Refuse what can never work, before a trial is spent on it."""
    if inspect.isclass(function) or not callable(function):
        raise AgentLoadError(f"{name} is a {'class' if inspect.isclass(function) else type(function).__name__}, not a function. "
                             "An agent is a function that takes the task and returns the report.")
    inner = function
    while isinstance(inner, functools.partial):
        inner = inner.func
    for candidate in (inner, getattr(type(inner), "__call__", None)):
        if inspect.isgeneratorfunction(candidate) or inspect.isasyncgenfunction(candidate):
            raise AgentLoadError(f"{name} uses yield. An agent must return its report.")
    try:
        signature = inspect.signature(function)
    except (TypeError, ValueError):
        return
    try:
        signature.bind(None)
    except TypeError:
        raise AgentLoadError(f"{name}{signature} must take exactly one argument, the task: def agent(task)") from None


__all__ = ["AgentLoadError", "load_agent"]
