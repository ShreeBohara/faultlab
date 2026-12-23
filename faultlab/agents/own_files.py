"""The files that belong to one agent: its own file, and the files beside it that its code imports.

Python keeps one module per name in a program. Two versions of an agent, each with its own ``tools.py``, would therefore
silently share one of the two. ``OwnFiles`` reads the import statements, finds the files they mean, refuses a second agent
whose files clash with those of the first, and makes sure that each name brings the file that was read and hashed, also when
the import runs much later.

Found are imports at the top, inside functions and in the agent's own helpers, and ``importlib.import_module`` or
``__import__`` with the name written out. Not found are names put together while the agent runs, and files that the code opens.
"""

from __future__ import annotations

import ast
from hashlib import sha256
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
from typing import Any
import warnings

from faultlab.agents.task import PYTHON

_INSTALLED = ("site-packages", "dist-packages")
_KNOWS_ITS_FOLDER = (b"__file__", b"__path__", b"importlib.resources", b"pkgutil")
_WHAT_TO_DO = "Run the two agents as two separate commands, or rename one of the files."


class Clash(Exception):
    """Two agents in this program would share a file that is not the same; the message names both and says what to do."""


class OwnFiles:
    """The files of one agent. On ``sys.meta_path`` it also answers for their names; there it is the record for later agents.

    ``package`` is the package the agent's module belongs to, when Python imported it as part of one.
    """

    def __init__(self, path: Path, source: bytes, package: str = ""):
        parts = package.split(".") if package else []
        if parts and list(path.parent.parts[-len(parts):]) != parts:
            parts = []
        self.path, self.base = path, path.parents[len(parts)]
        self.only = parts[:1] if self.base.name in _INSTALLED else None         # an installed agent: its own package, no other
        self.files: dict[str, tuple[Path, bytes]] = {}                          # module name -> its file, and the bytes read
        self.outside: set[str] = set()                                          # what the agent imports from elsewhere
        self.shadowed: str | None = None                                        # an installed module with the agent file's name
        self.answers = self.opened = False
        todo = [(source, ".".join(parts))]
        while todo:
            source, package = todo.pop()
            for name in sorted(_imported(source, package)):
                todo += self._take(name)

    @property
    def digests(self) -> dict[str, str]:
        return {file.relative_to(self.base).as_posix(): sha256(source).hexdigest() for file, source in self.files.values() if file != self.path}

    def _take(self, name: str) -> list[tuple[bytes, str]]:
        """Follow ``a.b.c`` through the folder; the files met for the first time, each with the package it is in."""
        folder, parts, new = self.base, name.split("."), []
        top = parts[0]
        if top in self.outside or (self.only is not None and top not in self.only):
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
        """The installed module of this name, leaving out the agent's own folder and those of other agents."""
        if name in sys.builtin_module_names:
            return importlib.util.find_spec(name)
        closed = {str(self.base)} | {str(other.base) for other in self.others() if other.opened}
        spec = importlib.machinery.PathFinder.find_spec(name, [entry for entry in sys.path if str(Path(entry or ".").resolve()) not in closed])
        return spec if spec is not None and spec.loader is not None else None

    def others(self) -> list["OwnFiles"]:
        return [item for item in sys.meta_path if isinstance(item, OwnFiles) and item is not self]

    # -- what must not happen silently ---------------------------------------------------------------------------------

    def check(self) -> None:
        """Raise ``Clash`` if one of the names means, or would later mean, a different file for another agent."""
        others = self.others()
        for name, (file, source) in sorted(self.files.items()):
            loaded = sys.modules.get(name)
            if loaded is not None:
                self._compare(name, file, source, *_what_is_loaded(loaded))
            for other in others:
                if name in other.files:
                    self._compare(name, file, source, *other.files[name])
                elif loaded is None and name in other.outside:
                    raise Clash(f"{self.path} imports {name} from {file}, but {other.path}, loaded before it, imports another {name}, "
                                f"not that file. {_WHAT_TO_DO}")
        folders = [other for other in others if other.opened and other.base != self.base]
        for name in sorted(self.outside) if folders else ():
            origin = _origin(name)
            for other in folders:
                if origin in (other.base / f"{name}.py", other.base / name / "__init__.py"):
                    raise Clash(f"{self.path} imports {name}, which is not in its own folder. It would get {origin}, which belongs to "
                                f"another agent, {other.path}. {_WHAT_TO_DO}")

    def _compare(self, name: str, file: Path, source: bytes, taken: Path | None, content: bytes | None) -> None:
        if taken is not None and _same_file(taken, file):
            if content != source:
                raise Clash(f"{file} has changed since this program loaded it, and Python still uses the old one. Start the program again.")
        elif taken is None or str(taken).startswith(PYTHON) or any(part in _INSTALLED for part in taken.parts):
            raise Clash(f"{self.path} imports {name} from {file}, but this program already uses {taken or 'a module of Python itself'} "
                        "under that name. Rename your file.")
        elif content != source or any(word in source for word in _KNOWS_ITS_FOLDER):
            raise Clash(f"{self.path} imports {name} from {file}, but this program already uses {taken} "
                        f"under the name {name}, and one of them would silently take the place of the other. {_WHAT_TO_DO}")

    # -- on sys.meta_path ----------------------------------------------------------------------------------------------

    def _is_known(self) -> bool:
        return any((other.path, other.files, other.outside, other.answers) == (self.path, self.files, self.outside, self.answers)
                   for other in self.others())

    def remember(self) -> None:
        """Only keep the record: Python already knows where to find these files."""
        if not self._is_known():
            sys.meta_path.append(self)

    def open(self) -> None:
        """Answer for the names of these files. The folder also goes to the end of ``sys.path``, for names only known later."""
        self.answers = True
        if self._is_known():
            return
        sys.meta_path.insert(0, self)
        if all(Path(entry or ".").resolve() != self.base for entry in sys.path):
            self.opened = True
            sys.path.append(str(self.base))

    def forget(self) -> None:
        """Undo ``open`` after a failed load, with the modules it brought in, so that a mended agent can be loaded again."""
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        if self.opened and str(self.base) in sys.path:
            sys.path.remove(str(self.base))
        for name, module in list(sys.modules.items()):
            loader = getattr(module, "__loader__", None)
            if isinstance(loader, _AsRead) and loader.owner is self:
                del sys.modules[name]

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> importlib.machinery.ModuleSpec | None:
        if not self.answers:
            return None
        if name == self.shadowed:
            return self._elsewhere(name)
        if name not in self.files:
            return None
        file, source = self.files[name]
        return importlib.util.spec_from_file_location(name, file, loader=_AsRead(name, file, source, self),
                                                      submodule_search_locations=[str(file.parent)] if file.name == "__init__.py" else None)


class _AsRead(importlib.machinery.SourceFileLoader):
    """Runs exactly the bytes that were read and hashed, even if the file has been edited since."""

    def __init__(self, name: str, file: Path, source: bytes, owner: OwnFiles):
        super().__init__(name, str(file))
        self.source, self.owner = source, owner

    def path_stats(self, path):
        raise OSError("not from the cache")

    def get_data(self, path):
        return self.source if str(path) == self.path else super().get_data(path)


def _imported(source: bytes, package: str) -> set[str]:
    """Every module name the code imports, written in full. ``from a import b`` may mean the module ``a.b``, so both are given."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")            # Python says them again when it runs the file
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return set()                                   # the import itself will say so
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
    return {name for name in names if all(part.isidentifier() for part in name.split("."))}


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


def _same_file(one: Path, two: Path) -> bool:
    try:
        return os.path.samefile(one, two)
    except OSError:
        return one == two


def _what_is_loaded(module: Any) -> tuple[Path | None, bytes | None]:
    loader, file = getattr(module, "__loader__", None), getattr(module, "__file__", None)
    if isinstance(loader, _AsRead):
        return Path(loader.path), loader.source
    if not isinstance(file, str):
        return None, None
    try:
        return Path(file), Path(file).read_bytes()
    except OSError:
        return Path(file), None


def _origin(name: str) -> Path | None:
    """The file that ``import name`` would bring now."""
    try:
        spec = importlib.util.find_spec(name)
    except Exception:                                  # a module without a spec, or somebody else's finder
        return None
    return Path(spec.origin).resolve() if spec is not None and spec.has_location and spec.origin else None


__all__ = ["Clash", "OwnFiles"]
