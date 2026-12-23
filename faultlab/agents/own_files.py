"""The files that belong to one agent: its own file, and the helper files that its code imports.

``OwnFiles`` is for an agent named by its path. It works in the agent's own process: it reads the import statements, finds the
files they mean beside the agent, and makes sure that each name brings the file that was read and hashed, also when the import
runs much later. What the agent loads from other folders, such as a ``src/`` that it opens itself, shows only when it runs: each such
file is told to the lab at that moment. ``FilesPythonFinds`` is for an agent given as a function: its helpers are the files Python finds, wherever they
lie. Python keeps one module per name in a program, so two such agents, each with its own ``tools.py``, would silently share
one of the two. That is refused.

Found are imports at the top, inside functions and in the agent's own helpers, and ``importlib.import_module`` or
``__import__`` with the name written out. Not found are names put together while the agent runs, and files that the code opens.
So for functions ``look`` also compares with what Python has really loaded, before and after each trial. That covers folders
which an agent puts on ``sys.path`` itself, such as its own ``src/``.
"""

from __future__ import annotations

import ast
from collections import Counter
import functools
from hashlib import sha256
import importlib.machinery
import importlib.metadata
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Callable
import warnings

import faultlab
from faultlab.agents.folders import from_home
from faultlab.agents.task import PYTHON

_INSTALLED = ("site-packages", "dist-packages")
_KNOWS_ITS_FOLDER = (b"__file__", b"__path__", b"importlib.resources", b"pkgutil")
_TWO_AGENTS = "Name the agents by their path, so that each runs in a process of its own, or rename one of the files."
_NOT_TWO_AGENTS = "Rename one of the two files."
_ROOT = Path(faultlab.__file__).resolve().parents[1]
_NOT_THE_AGENTS = tuple({Path(PYTHON), Path(PYTHON).resolve(), *(_ROOT / name for name in ("faultlab", "effectsafe", "taskpacks", "backend/app"))})


class Clash(Exception):
    """The agent would run, or has run, another file than its own; the message names both and says what to do."""

    def __init__(self, message: str, *paths: Path | None):
        super().__init__(message)
        named = {path: from_home(path.resolve()).parts for path in paths if path is not None}
        parts = next((number for number in (2, 3, 4) if len({ends[-number:] for ends in named.values()}) == len(set(named.values()))), 5)
        for path in sorted(named, key=lambda path: -len(str(path))):
            message = message.replace(str(path), "/".join(named[path][-parts:]))
        self.short = message                           # for the record: no full path, and not the name of the home folder


class _Files:
    """What the code of an agent imports. ``_take`` says where a name leads."""

    def __init__(self, path: Path, source: bytes, package: str = "", base: Path | None = None):
        self.path, self.base = path, base or path.parent
        self.files: dict[str, tuple[Path, bytes]] = {}                          # module name -> its file, and the bytes read
        self.outside: set[str] = set()                                          # what the agent imports from elsewhere
        todo = [(source, package)]
        while todo:
            source, package = todo.pop()
            for name in sorted(_imported(source, package)):
                todo += self._take(name)

    def _take(self, name: str) -> list[tuple[bytes, str]]:
        raise NotImplementedError

    def others(self) -> list["FilesPythonFinds"]:
        return [item for item in sys.meta_path if isinstance(item, FilesPythonFinds) and item is not self]

    def _compare(self, name: str, file: Path, source: bytes, taken: Path | None, content: bytes | None) -> None:
        imports = "imports" if name in self.files or name.partition(".")[0] in self.outside else "may import"
        if taken is not None and _same_file(taken, file):
            if content != source:
                raise Clash(f"{file} has changed since this program loaded it, and Python still uses the old one. Start the program again.", file)
        elif taken is None or str(taken).startswith(PYTHON) or any(part in _INSTALLED for part in taken.parts):
            raise Clash(f"{self.path} {imports} {name} from {file}, but this program already uses {taken or 'a module without a file'} "
                        "under that name. Rename your file.", self.path, file, taken)
        elif content != source or any(word in source for word in _KNOWS_ITS_FOLDER):
            agents = any(other._holds(name, taken) or name in other.files and _same_file(other.files[name][0], taken)
                         for other in self.others())
            raise Clash(f"{self.path} {imports} {name} from {file}, but this program already uses {taken} "
                        f"under the name {name}, and one of them would silently take the place of the other. "
                        f"{_TWO_AGENTS if agents else _NOT_TWO_AGENTS}", self.path, file, taken)


class OwnFiles(_Files):
    """The files of the one agent of this process. On ``sys.meta_path`` it answers for their names."""

    shadowed: str | None = None                        # an installed module with the agent file's name
    tell: Callable[[str, str, Path, str], None]        # is given each file from another folder that runs: module, name, place, sha256

    def __init__(self, path: Path, source: bytes):
        super().__init__(path, source)
        self._told: set[str] = set()

    @property
    def digests(self) -> dict[str, str]:
        return {file.relative_to(self.base).as_posix(): sha256(source).hexdigest() for file, source in self.files.values() if file != self.path}

    def _take(self, name: str) -> list[tuple[bytes, str]]:
        """Follow ``a.b.c`` through the folder; the files met for the first time, each with the package it is in."""
        folder, parts, new = self.base, name.split("."), []
        top = parts[0]
        if top in self.outside or self.base.name in _INSTALLED:
            self.outside.add(top)
            return new
        for number, part in enumerate(parts, 1):
            dotted, start = ".".join(parts[:number]), folder / part / "__init__.py"
            file = start if _is_file(start) and _has(folder, part) else folder / f"{part}.py"
            if not _is_file(file):
                if not (_has(folder, part) and (folder / part).is_dir()) or (number == 1 and self._elsewhere(top)):
                    if number == 1:
                        self.outside.add(top)
                    break
            elif number == 1 and file == self.path and self._elsewhere(top):    # openai.py imports the installed openai
                self.shadowed = top
                self.outside.add(top)
                break
            elif dotted not in self.files:
                self.files[dotted] = (file, file.read_bytes())
                new.append((self.files[dotted][1], dotted if file == start else dotted.rpartition(".")[0]))
            if file != start and _is_file(file):
                break
            folder = folder / part
        return new

    def _elsewhere(self, name: str) -> importlib.machinery.ModuleSpec | None:
        """The module of this name that is not in the agent's folder."""
        if name in sys.builtin_module_names:
            return importlib.util.find_spec(name)
        spec = importlib.machinery.PathFinder.find_spec(name, [entry for entry in sys.path if _folder(entry) != self.base])
        return spec if spec is not None and spec.loader is not None else None

    def open(self) -> None:
        """Answer for the names of these files. The folder also goes to the end of ``sys.path``, for names only known later.

        ``Clash`` if FaultLab or Python itself already uses one of the names for another file."""
        for name, (file, source) in sorted(self.files.items()):
            if name in sys.modules:
                self._compare(name, file, source, *_what_is_loaded(sys.modules[name]))
        sys.meta_path.insert(0, self)
        if all(_folder(entry) != self.base for entry in sys.path):
            sys.path.append(str(self.base))

    def look(self) -> None:
        """Tell of the files that came without ``find_spec``: compiled ones, and those that the agent loads by their place. Their
        content is read only now."""
        for name, module in sys.modules.copy().items():
            file = _what_is_loaded(module, read=False)[0]
            if file is not None and name not in self.files and name not in self._told and self._is_the_agents(file):
                try:
                    self._ran(name, file, file.read_bytes())
                except OSError:
                    pass                               # it was removed a moment ago

    def _ran(self, name: str, file: Path, source: bytes) -> None:
        self._told.add(name)
        self.outside.discard(name.partition(".")[0])
        self.tell(name, file.relative_to(self.base).as_posix() if file.is_relative_to(self.base) else name, file, sha256(source).hexdigest())

    def _is_the_agents(self, file: Path) -> bool:
        """Not what an agent writes into the folder for temporary files and imports from there: that is its work, and not its code."""
        temporary = _temporary_folder()
        return file != self.path and not (_is_installed(file.parent) or _is_pythons_or_faultlabs(file.parent)) and _is_file(file) and \
            (temporary is None or not file.resolve().is_relative_to(temporary) or self.base.is_relative_to(temporary))

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> importlib.machinery.ModuleSpec | None:
        if name == self.shadowed:
            return self._elsewhere(name)
        if name not in self.files:
            return self._from_another_folder(name, path, target)
        file, source = self.files[name]
        return importlib.util.spec_from_file_location(name, file, loader=_AsRead(name, file, source),
                                                      submodule_search_locations=[str(file.parent)] if file.name == "__init__.py" else None)


    def _from_another_folder(self, name: str, path: Any, target: Any) -> importlib.machinery.ModuleSpec | None:
        """What Python's other finders find. If it is a file of the agent, exactly what is read here runs, and is told when it does."""
        finders = sys.meta_path.copy()
        for finder in finders[finders.index(self) + 1:]:
            spec = finder.find_spec(name, path, target) if hasattr(finder, "find_spec") else None
            if spec is not None:
                break
        else:
            return None
        if type(spec.loader) is importlib.machinery.SourceFileLoader and self._is_the_agents(file := Path(spec.loader.path)):
            try:
                source = file.read_bytes()
            except OSError:
                return spec                            # Python itself will say so
            spec.loader = _AsRead(name, spec.loader.path, source, lambda: self._ran(name, file, source))
        return spec


class _AsRead(importlib.machinery.SourceFileLoader):
    """Runs exactly the bytes that were read and hashed, even if the file has been edited since. ``runs`` is called just before."""

    def __init__(self, name: str, file: Path | str, source: bytes, runs: Callable[[], None] = lambda: None):
        super().__init__(name, str(file))
        self.source, self.runs = source, runs

    def path_stats(self, path):
        raise OSError("not from the cache")

    def get_data(self, path):
        if str(path) != self.path:
            return super().get_data(path)
        self.runs()
        return self.source


class FilesPythonFinds(_Files):
    """The files of an agent given as a function. ``package`` is the package its module belongs to.

    Python has already imported that module, and will import the rest by its own rules. So each name is looked up as Python
    does it: the loaded module, otherwise the first match, without running anything. What counts is every file that is not
    Python's own, not installed and not part of FaultLab. It is known by its module name, because it can lie anywhere.
    On ``sys.meta_path`` it only is the record for later agents.
    """

    def __init__(self, path: Path, source: bytes, package: str = ""):
        parts = package.split(".") if package else []
        in_package = parts and list(path.parent.parts[-len(parts):]) == parts
        self.package = parts[0] if parts and _is_installed(path.parent) else None      # an installed agent: its own package, no other
        self._specs: dict[str, tuple[Path | None, Any, Any] | None] = {}
        self.added: set[Path] = set()                  # the folders this agent has put on ``sys.path``
        self._path = list(sys.path)                    # at the last look
        self._seen: set[str] = set()                   # the loaded modules that ``look`` has compared
        self._found: Clash | None = None
        self._before = frozenset(sys.modules)          # loaded before this agent, so not because of it
        super().__init__(path, source, package, path.parents[len(parts)] if in_package else path.parent)

    @property
    def digests(self) -> dict[str, str]:
        return {name: sha256(source).hexdigest() for name, (file, source) in self.files.items() if not _same_file(file, self.path)}

    def _take(self, name: str) -> list[tuple[bytes, str]]:
        parts, new = name.split("."), []
        if parts[0] in self.outside:
            return new
        for number in range(1, len(parts) + 1):
            dotted = ".".join(parts[:number])
            if dotted not in self._specs:
                self._specs[dotted] = self._find(dotted)
                file, folders, loader = self._specs[dotted] or (None, None, None)
                if file is not None and self._counts(dotted, file):
                    source = _what_is_loaded(sys.modules[dotted])[1] if dotted in sys.modules else None
                    source = _read(file, loader) if source is None else source
                    self.files[dotted] = (file, source)
                    if file.suffix == ".py":
                        new.append((source, dotted if folders is not None else dotted.rpartition(".")[0]))
                elif number == 1 and (file is not None or not any(self._counts(dotted, Path(folder)) for folder in folders or ())):
                    self.outside.add(dotted)
            if self._specs[dotted] is None or self._specs[dotted][1] is None or parts[0] in self.outside:
                break                                  # not a module, or one without modules inside it
        return new

    def _find(self, name: str) -> tuple[Path | None, Any, Any] | None:
        """The file of a module, the folders for the modules inside it, and its loader; None when Python finds no such module."""
        module = sys.modules.get(name)
        if name in sys.modules:
            if module is None:                         # Python's way to say that this name must not be imported
                return None
            facts = _facts(module)
            folders = facts.get("__path__")
            return _what_is_loaded(module, read=False)[0], None if folders is None else list(folders), facts.get("__loader__")
        parent = name.rpartition(".")[0]
        spec = _spec(name, self._specs[parent][1] if parent else None)
        if spec is None:
            return None
        inside = spec.submodule_search_locations
        return Path(spec.origin) if spec.has_location and spec.origin else None, None if inside is None else list(inside), spec.loader

    def _counts(self, name: str, file: Path) -> bool:
        if _is_installed(file.parent):
            return self.package is not None and name.partition(".")[0] == self.package
        return not _is_pythons_or_faultlabs(file.parent)

    def check(self) -> None:
        """Raise ``Clash`` if an earlier agent uses another file under one of the names."""
        for name, (file, source) in sorted(self.files.items()):
            for other in self.others():
                if name in other.files:
                    self._compare(name, file, source, *other.files[name])

    def look(self, ran: bool = True) -> None:
        """Compare what Python has loaded since the last look with this agent's files. Reading the text cannot find every import.

        ``Clash`` if a name of this agent brought another file, or if a module came from a folder of another agent although
        this one has a different file of that name. Nobody can see which of the two agents asked for it, so in doubt it is a
        clash. Once found it stays: Python keeps the module, so every later trial would run it too.
        ``ran``: the agent has run since the last look, so what is new on ``sys.path`` is its own.
        """
        if ran:
            self._claim()
        self._path = list(sys.path)
        if self._found is not None:
            raise self._found
        others = [other for other in self.others() if other.base != self.base]
        modules = {name: module for name, module in sys.modules.copy().items() if name not in self._seen}
        try:
            for name, module in modules.items():
                if name in self.files:
                    self._compare(name, *self.files[name], *_what_is_loaded(module))
                elif others and name.partition(".")[0] not in sys.stdlib_module_names:
                    taken, content = _what_is_loaded(module, read=False)
                    owners = [other for other in others if name not in other._before and other._holds(name, taken)] if taken is not None else []
                    if owners:
                        self._compare_beside(name, taken, content)
                        if not (_is_installed(taken.parent) or _is_pythons_or_faultlabs(taken.parent)):
                            self._compare_alone(name, taken, content)
        except Clash as clash:
            self._found = clash
            raise
        self._seen |= set(modules)

    def _claim(self) -> None:
        """What is new on ``sys.path`` since the last look was put there by this agent."""
        if sys.path != self._path:
            new = {_folder(entry) for entry in Counter(sys.path) - Counter(self._path)} - self.added
            if new:
                self.added |= new
                self._seen.clear()                     # a module seen before may have a rival in the new folder

    def _compare_beside(self, name: str, taken: Path, content: bytes | None) -> None:
        """``name`` comes from another agent's folder: is there a file for it here as well?"""
        folder = self.base.joinpath(*name.split("."))
        for file in (folder / "__init__.py", folder.with_name(f"{folder.name}.py")):
            if _is_file(file) and file != self.path:
                return self._compare(name, file, file.read_bytes(), taken, _read(taken) if content is None else content)

    def _compare_alone(self, name: str, taken: Path, content: bytes | None) -> None:
        """``name`` comes from a folder of another agent: would this agent get another file if it were alone in the program?"""
        file = self._alone(name)
        if file is not None and not _same_file(file, taken):
            self._compare(name, file, _read(file), taken.resolve(), _read(taken) if content is None else content)

    def _alone(self, name: str) -> Path | None:
        """The file for ``name`` without the folders that only other agents put on ``sys.path``. For a name that the code of this
        agent does not show, only its own folders count: a file of that name elsewhere need not have to do with it."""
        shown = name.partition(".")[0] in self.outside
        foreign = {folder for other in self.others() if other.base != self.base for folder in other.added}
        folders = [entry for entry in sys.path if (folder := _folder(entry)) in self.added or shown and folder not in foreign]
        spec, parts = None, name.split(".")
        for number in range(1, len(parts) + 1):
            try:
                spec = importlib.machinery.PathFinder.find_spec(".".join(parts[:number]), folders)
                folders = list(spec.submodule_search_locations or ()) if spec is not None else []
            except Exception:                          # a folder with a finder of somebody else
                return None
        return Path(spec.origin).resolve() if spec is not None and spec.has_location and spec.origin else None

    def _holds(self, name: str, file: Path) -> bool:
        """Whether ``name`` could bring this file because of this agent: from a folder that it put on ``sys.path``."""
        up = name.count(".") + (file.stem == "__init__")
        return bool(self.added) and up < len(file.parents) and file.parents[up].resolve() in self.added

    @property
    def wrong(self) -> str | None:
        return self._found and self._found.short

    def remember(self) -> None:
        """Keep the record for later agents. Python already knows where to find these files."""
        for other in self.others():
            if (other.path, other.files, other.outside) == (self.path, self.files, self.outside):
                self.added = other.added               # one record, whichever of the two runs
                return
        sys.meta_path.append(self)

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> None:
        return None


@functools.lru_cache(maxsize=4096)
def _imported(source: bytes, package: str) -> frozenset[str]:
    """Every module name the code imports, written in full. ``from a import b`` may mean the module ``a.b``, so both are given."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")            # Python says them again when it runs the file
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return frozenset()                             # the import itself will say so
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            module = _in_full("." * node.level + (node.module or ""), package)
            names |= {module} | {f"{module}.{alias.name}" for alias in node.names if alias.name != "*"} if module else set()
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            if getattr(node.func, "attr", getattr(node.func, "id", None)) in ("import_module", "__import__"):
                names.add(_in_full(node.args[0].value, package))
    return frozenset(name for name in names if all(part.isidentifier() for part in name.split(".")))


def _in_full(name: str, package: str) -> str:
    """``..b`` inside the package ``x.y`` is ``x.b``; an empty text when there is no such package."""
    bare = name.lstrip(".")
    level = len(name) - len(bare)
    if not level:
        return name
    parts = package.split(".") if package else []
    if level > len(parts):
        return ""
    return ".".join(parts[:len(parts) - level + 1] + ([bare] if bare else []))


def _has(folder: Path, name: str) -> bool:
    """Whether the folder has exactly this name. A Mac would also find ``tools.py`` under ``Tools.py``; Python does not."""
    try:
        return name in os.listdir(folder)
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    return path.is_file() and _has(path.parent, path.name)


def _folder(entry: Any) -> Path:
    """An entry of ``sys.path`` as a folder."""
    return Path(os.fsdecode(entry) or ".").resolve()


def _same_file(one: Path, two: Path) -> bool:
    try:
        return os.path.samefile(one, two)
    except OSError:
        return one == two


@functools.lru_cache(maxsize=4096)
def _is_installed(folder: Path) -> bool:
    return any(part in _INSTALLED for place in (folder, folder.resolve()) for part in place.parts)


@functools.lru_cache(maxsize=4096)
def _is_pythons_or_faultlabs(folder: Path) -> bool:
    return any(place.is_relative_to(other) for place in (folder, folder.resolve()) for other in _NOT_THE_AGENTS)


@functools.lru_cache(maxsize=1)
def _temporary_folder() -> Path | None:
    try:
        return Path(tempfile.gettempdir()).resolve()
    except OSError:
        return None


def _read(path: Path, loader: Any = None) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        if not hasattr(loader, "get_data"):
            raise
        return loader.get_data(str(path))              # such as a module inside a .zip


def _facts(module: Any) -> dict:
    """A module's own names, read without waking up one that loads itself on first use."""
    try:
        return object.__getattribute__(module, "__dict__")
    except AttributeError:
        return {}


def _what_is_loaded(module: Any, read: bool = True) -> tuple[Path | None, bytes | None]:
    facts = _facts(module)
    loader, file = facts.get("__loader__"), facts.get("__file__")
    if not isinstance(file, str):
        return None, None
    try:
        return Path(file), _read(Path(file), loader) if read else None
    except OSError:
        return Path(file), None


def _spec(name: str, folders: list | None) -> importlib.machinery.ModuleSpec | None:
    """What Python's import would find, without importing the package that ``name`` is in, as ``importlib.util.find_spec`` does."""
    for finder in list(sys.meta_path):
        try:
            spec = finder.find_spec(name, folders)
        except Exception:                              # somebody else's finder, or one that refuses this name
            return None
        if spec is not None:
            return spec
    return None


def packages(names: set[str]) -> dict[str, str | None]:
    """The version of each installed package that an agent imports, by the name it is imported under; None when it is not known."""
    found = {}
    for name in sorted(names - sys.stdlib_module_names - {"__main__", "faultlab", "effectsafe"}):
        try:
            found[name] = importlib.metadata.version(name)
        except (importlib.metadata.PackageNotFoundError, ValueError):
            version = _facts(sys.modules.get(name)).get("__version__")
            found[name] = version if isinstance(version, str) else None
    return found


__all__ = ["Clash", "FilesPythonFinds", "OwnFiles", "packages"]
