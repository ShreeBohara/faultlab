"""Turn ``"my_agent.py:agent"`` or a Python function into an agent the lab can run.

Loading a file runs it. Do it only for a file the user named on their own command line or in their own test, never for a name
that came from a request, a bundle or saved data.
"""

from __future__ import annotations

import functools
from hashlib import sha256
import inspect
import itertools
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Any, Callable

from faultlab.agents.function_agent import FunctionAgent
from faultlab.agents.own_files import Clash, FilesPythonFinds, OwnFiles
from faultlab.agents.process import AgentNotReady, PathAgent, load_once
from faultlab.core import FaultLabError
from faultlab.lab.session import AgentError

_numbers = itertools.count(1)


class AgentLoadError(FaultLabError, ValueError):
    """The agent could not be loaded; the message says why and what to change."""


def load_agent(agent: str | Callable, *, settings: dict | None = None, model: str | None = None) -> FunctionAgent:
    """The adapter for a user's agent, given as ``"path/to/my_agent.py:function"`` or as the function itself.

    ``settings`` is a small JSON object that becomes part of the agent's identity. It is required for a callable that carries
    values its file does not show, such as a closure or a ``functools.partial``. ``model`` names the model for the record.

    The helper files that its code imports belong to the agent: for a path the files beside it, for a function those that Python
    finds, wherever they lie (see ``own_files``). Two agents in one program whose files clash, such as two different
    ``tools.py``, are refused: run them as two separate commands.
    """
    settings = _settings(settings)
    if model is not None and (not isinstance(model, str) or not 1 <= len(model) <= 200):
        raise AgentLoadError("model must be a name of 1 to 200 characters")
    if isinstance(agent, str):
        path, name = _split(agent)
        source = _read(path)
        own = _checked(lambda: OwnFiles(path, source))
        try:
            answer = load_once(path, name)
        except AgentError as error:
            raise AgentLoadError(f"{path.name} could not be loaded: {error.message}") from None
        except AgentNotReady as error:
            raise AgentLoadError(f"{path.name} could not be loaded: {error}") from None
        if "loaded" not in answer:
            raise AgentLoadError(str(answer.get("refused")))
        return PathAgent(path, file_name=path.name, function_name=name, file_sha256=sha256(source).hexdigest(),
                         own=own, settings=settings, model=model)
    if not callable(agent):
        raise AgentLoadError(f'Give a function, or a string such as "my_agent.py:agent", not a {type(agent).__name__}')
    _check(agent, getattr(agent, "__qualname__", type(agent).__name__))
    path, name = _origin(agent, settings)
    source, home = _read(path), sys.modules.get(getattr(agent, "__module__", None) or "")
    own = _checked(lambda: FilesPythonFinds(path, source, getattr(home, "__package__", None) or ""))
    _checked(own.check)
    _checked(own.look)
    own.remember()
    return FunctionAgent(agent, file_name=path.name, function_name=name, file_sha256=sha256(source).hexdigest(),
                         own=own, settings=settings, model=model, folder=path.parent)


def load_here(file: str, name: str) -> tuple[Callable, dict[str, str]]:
    """In the agent's own process: run the file. Gives the function, and the hash of each file (its own under "")."""
    path = Path(file)
    source = _read(path)
    own = _checked(lambda: OwnFiles(path, source))
    _checked(own.check)
    function = _find(_execute(path, source, own, name), name, path)
    _check(function, f"{path.name}:{name}")
    _checked(own.look)
    return function, {"": sha256(source).hexdigest(), **own.digests}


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


def _execute(path: Path, source: bytes, own: OwnFiles, name: str) -> ModuleType:
    """Run exactly the bytes that were read and hashed, as a module of its own, with the file's folder open to its imports."""
    try:
        code = compile(source, str(path), "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as error:         # ValueError: null bytes
        line = f", line {error.lineno}" if getattr(error, "lineno", None) else ""
        raise AgentLoadError(f"{path.name}{line} is not valid Python: {getattr(error, 'msg', None) or error}") from None
    # A private name: the file may be called like an installed module without replacing it.
    module = ModuleType(f"_faultlab_agent_{next(_numbers)}_{path.stem}")
    module.__file__ = str(path)
    own.open()
    sys.modules[module.__name__] = module
    try:
        exec(code, module.__dict__)
    except (Exception, SystemExit) as error:
        _undo(module, own)
        raise AgentLoadError(f"{path.name} failed while it was loading: {type(error).__name__}: {str(error)[:300]}"
                             + _package_hint(path, error, name)) from error
    return module


def _undo(module: ModuleType, own: OwnFiles) -> None:
    sys.modules.pop(module.__name__, None)
    own.forget()


def _checked(step: Callable[[], Any]) -> Any:
    try:
        return step()
    except Clash as error:
        raise AgentLoadError(str(error)) from None
    except OSError as error:
        raise AgentLoadError(f"{error.filename} cannot be read: {error.strerror}") from None


def _package_hint(path: Path, error: BaseException, function: str) -> str:
    """What to do when a file inside a package was named: loaded by its path, it does not know its package."""
    names, folder = [path.stem], path.parent
    while (folder / "__init__.py").is_file() and folder.name.isidentifier():
        names.insert(0, folder.name)
        folder = folder.parent
    missing = getattr(error, "name", None) or ""
    if len(names) == 1 or not isinstance(error, ImportError) or not ("relative import" in str(error) or missing.partition(".")[0] == names[0]):
        return ""
    return (f". This file is part of the package {'.'.join(names[:-1])}. Make a small file in {folder}, for example "
            f"run_agent.py, with the line \"from {'.'.join(names)} import {function}\", and name it instead: run_agent.py:{function}")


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
