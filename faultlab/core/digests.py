"""File and tree digests, and which source files the running program was made of.

``tree_digest`` equals the legacy ``app.lab.configuration.tree_hash``.

``LOADED`` answers "which code ran?". A file on disk says that only until somebody edits it, so each source file is read
once, as soon as possible after Python has loaded it, and that reading stays, also when the file changes later. ``look`` reads
whatever was loaded since the last look. A file that changed in between could be either version: it is reported as not certain.
Only names and contents count, never folders, so a checkout and an install of the same code agree.

It cannot see: a module of FaultLab's that the program loaded, and somebody edited, before FaultLab itself was imported; code
that was changed in memory; and what a module imports by a name put together while it runs.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field, replace
from functools import cached_property
from hashlib import sha256
from importlib.util import find_spec, resolve_name
import os
from pathlib import Path
import sys
from threading import RLock
import time
from typing import Any, Callable

from faultlab.core.canonical import content_hash

OWN_PACKAGES = frozenset({"faultlab", "effectsafe", "taskpacks"})
# The three files of the orders checks as a checkout loads them; an install has them inside ``faultlab``. They are hashed only.
ORDERS_CHECKS = ("contracts/models.py", "contracts/task_text.py", "referee/checks.py")
_ORDERS_IN_CHECKOUT = frozenset("app." + path.removesuffix(".py").replace("/", ".") for path in ORDERS_CHECKS)
_CLOCK_STEP_NS = 20_000_000                            # the clock of a file system can lag a little behind the program's


def file_digest(path) -> str:
    return sha256(Path(path).read_bytes()).hexdigest()


def tree_digest(root, *, suffixes=(".py", ".md")) -> str:
    """A content digest over the reviewed files of one directory, keyed by relative path."""
    root = Path(root)
    files = {str(path.relative_to(root)): file_digest(path)
             for path in sorted(root.rglob("*"))
             if path.is_file() and path.suffix in suffixes and "__pycache__" not in str(path)}
    return content_hash(files)


@dataclass(frozen=True)
class Source:
    """One source file as it was when the program loaded it. ``certain`` is False when it may have been another version."""
    path: Path | None
    sha256: str | None                                 # None: it has no file that can be read (typed into a notebook, for example)
    certain: bool
    loaded: Any = None                                 # what tells one loading of a module from the next; None: not loaded, only read
    package: str = ""                                  # what its relative imports start from
    text: bytes = field(default=b"", repr=False)

    @cached_property
    def imports(self) -> frozenset[str]:
        """Every module name that its text imports, written in full."""
        return _imported(self.text, self.package)


class LoadedSources:
    def __init__(self):
        self._sources: dict[str, Source] = {}
        self._lock = RLock()
        self.changes = 0                               # goes up when a file is read, so that callers can keep what they worked out
        self._started = self._looked = time.time_ns()

    def look(self) -> None:
        """Read the files of all of FaultLab's modules that were loaded since the last look."""
        with self._lock:
            now = time.time_ns()
            for name, module in list(sys.modules.items()):
                if name.partition(".")[0] in OWN_PACKAGES or name in _ORDERS_IN_CHECKOUT:
                    self._note(name, module, self._looked)
            self._looked = now

    def source(self, name: str) -> Source | None:
        """The file of a module. One of FaultLab's that is not loaded is read from its folder; None when there is no such module."""
        with self._lock:
            module = sys.modules.get(name)
            if module is not None:
                # Of a module that is not FaultLab's, nobody knows when it was loaded: any change since the start is a doubt.
                self._note(name, module, self._looked if name.partition(".")[0] in OWN_PACKAGES else self._started)
            elif name not in self._sources and name.partition(".")[0] in OWN_PACKAGES and (path := _find(name)) is not None:
                self._keep(name, _read(name, path, path.name == "__init__.py", None, None))
            return self._sources.get(name)

    def reached(self, *names: str, without: Callable[[str], bool] = lambda name: False) -> dict[str, Source]:
        """These modules and all of FaultLab's that they import, directly or not, also inside functions, with the packages around them.

        Found by reading the import statements, so it does not depend on what else the program has loaded. A name that
        ``without`` accepts is left out, with what only it imports.
        """
        found: dict[str, Source] = {}
        todo = [part for name in names for part in _with_packages(name)]
        while todo:
            name = todo.pop()
            if name in found or without(name) or (source := self.source(name)) is None:
                continue
            found[name] = source
            for imported in source.imports:
                todo += _with_packages(imported) if imported.partition(".")[0] in OWN_PACKAGES else []
        return found

    def _note(self, name: str, module: Any, since: int) -> None:
        spec, known = getattr(module, "__spec__", None), self._sources.get(name)
        loaded = spec if spec is not None else module  # ``importlib.reload`` makes a new spec
        if known is not None and known.loaded is loaded:
            return
        file = getattr(module, "__file__", None)
        if file is None and hasattr(module, "__path__"):
            return                                     # a folder without a file of its own runs nothing
        if getattr(spec, "_initializing", False):
            since = None                               # Python is loading it at this moment
        source = _read(name, Path(file) if file else None, hasattr(module, "__path__"), loaded, since)
        if known is not None and known.loaded is None and known.sha256 == source.sha256 and source.sha256 is not None:
            source = replace(source, certain=True)     # the same text before and after
        self._keep(name, source)

    def _keep(self, name: str, source: Source) -> None:
        self._sources[name], self.changes = source, self.changes + 1


def _with_packages(name: str) -> list[str]:
    """``a.b.c`` with ``a`` and ``a.b``, whose files Python runs first. Around a module of somebody else's, only the module."""
    parts = name.split(".")
    return [".".join(parts[:number]) for number in range(1, len(parts) + 1)] if parts[0] in OWN_PACKAGES else [name]


def _read(name: str, path: Path | None, is_package: bool, loaded: Any, since: int | None) -> Source:
    try:
        path = path.absolute()
        certain = since is None or path.stat().st_ctime_ns < since - _CLOCK_STEP_NS
        data = path.read_bytes()
    except (AttributeError, OSError):
        return Source(None, None, False, loaded)
    package = name if is_package else name.rpartition(".")[0]
    text = b"" if name.endswith(".referee.checks") else data                                   # the orders checker is hashed only
    return Source(path, sha256(data).hexdigest(), certain, loaded, package, text)


def _find(name: str) -> Path | None:
    top, *inner = name.split(".")
    spec = find_spec(top)
    if spec is None or not spec.origin:
        return None
    place = Path(spec.origin).parent.joinpath(*inner)
    start, module = place / "__init__.py", place.with_suffix(".py")
    if not inner:
        return start
    # A Mac also finds ``journal.py`` under ``Journal.py``, Python does not: compare with the names the folder really has.
    names = os.listdir(place.parent) if place.parent.is_dir() else ()
    if place.name in names and start.is_file():
        return start
    return module if module.name in names else None


def _imported(data: bytes, package: str) -> frozenset[str]:
    """The module names in a text's import statements. ``from a import b`` may mean the module ``a.b``, so both are given."""
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError):
        return frozenset()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            try:
                module = resolve_name("." * node.level + (node.module or ""), package)
            except ImportError:
                continue
            names |= {module} | {f"{module}.{alias.name}" for alias in node.names if alias.name != "*"}
    return frozenset(names)


def files_digest(sources: dict[str, Source]) -> str:
    """One digest for these files. A file that is not certain never gives the digest of one that is."""
    return content_hash({name: source.sha256 if source.certain else {"not_certain": source.sha256} for name, source in sources.items()})


LOADED = LoadedSources()
LOADED.look()


__all__ = ["LOADED", "LoadedSources", "ORDERS_CHECKS", "OWN_PACKAGES", "Source", "file_digest", "files_digest", "tree_digest"]
