"""Take the folders of the user's computer out of what an agent says, before it is sealed: people share that evidence.

A file that is not found already puts its full path, with the user's name and perhaps a client's, into the error text. Inside the
agent's folder or the current folder a path becomes relative (``./notes.txt``), the home folder becomes ``~`` and the folder for
temporary files ``<temp>``. The rest of the path, the file's name and all other words stay. A relative path always keeps its
``./``, so a value that is refused because it is a path cannot turn into a name that is accepted.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import unicodedata
from urllib.parse import quote

# What can stand inside a path that was written out: a break of the line (also shown as \n), or a quote that ends and one that begins.
_BREAK = r"(?:['\"]?(?:\r?\n|(?:\\r)?\\n)[ \t]*['\"]?|['\"][ \t]*['\"])?"
_SLASH = r"(?:[\\/]|%2F|%5C)"
_BETWEEN = rf"(?:{_SLASH}|['\"],[ ]?['\"])+"            # also a tuple of parts: ('/', 'Users', ...)
_PYTEST = re.compile(r"(?i)\b(pytest-of-)[^\s\\/'\"]+")  # the user's name, in the folders pytest makes


class Folders:
    """The folders to leave out for one agent; ``home`` is the folder of its file."""

    def __init__(self, home: Path | None = None):
        self.home, self._at_loading = home, _current()

    def text(self, text: str) -> str:
        rules = _rules(self.home, self._at_loading, _current(), _homes(), tempfile.gettempdir())
        for pattern, name in rules:
            text = pattern.sub(functools.partial(_shorter, name), text)
        return _PYTEST.sub(r"\1user", text)

    def value(self, value: Any) -> Any:
        """The same for every text in plain JSON. Without such a path it is the very same object."""
        if isinstance(value, str):
            text = self.text(value)
            return value if text == value else text
        if isinstance(value, dict):
            pairs = [(self.value(key), self.value(item)) for key, item in value.items()]
            same = all(new is old and item is value[old] for (new, item), old in zip(pairs, value))
            return value if same else dict(pairs)
        if isinstance(value, list):
            items = [self.value(item) for item in value]
            return value if all(new is old for new, old in zip(items, value)) else items
        return value


def from_home(path: Path) -> Path:
    """``path`` with the home folder written as ``~``."""
    homes = (home for one in _homes() for home in _forms(one) if path.is_relative_to(home))
    return next((Path("~", path.relative_to(home)) for home in homes), path)


def _shorter(name: str, match: re.Match) -> str:
    found = match.groupdict()
    if found.get("tail"):                              # a text that was cut in the middle of the home folder
        return f"...{name}"
    if found.get("cut"):
        return f"{name}..."
    inside = match.start() > 0 and (match.string[match.start() - 1].isalnum() or match.string[match.start() - 1] in "_-)")
    return ("/" if inside else "") + name + ("/" if found["more"] else "")


def _current() -> str | None:
    try:
        return os.getcwd()
    except OSError:                                    # it was deleted
        return None


def _homes() -> frozenset[str]:
    homes = {os.path.expanduser("~"), os.environ.get("HOME", ""), os.environ.get("USERPROFILE", "")}
    try:
        import pwd
        homes.add(pwd.getpwuid(os.getuid()).pw_dir)    # an agent may have changed HOME
    except (ImportError, KeyError):                    # Windows, or a user without an entry
        pass
    return frozenset(homes)


@functools.lru_cache(maxsize=32)
def _rules(agent: Path | None, at_loading: str | None, current: str | None, homes: frozenset[str], temp: str) -> list[tuple[re.Pattern, str]]:
    homes = {form for home in homes for form in _forms(home)}
    names = {form: "." for folder in (agent, at_loading, current) for form in _forms(folder)
             if not any(home.is_relative_to(form) for home in homes)}          # a folder above it would leave the user's name
    names = {form: "<temp>" for form in _forms(temp)} | names | {home: "~" for home in homes}
    longest_first = sorted(names, key=lambda folder: (-len(folder.parts), str(folder)))
    rules = [(re.compile(_whole(folder, names[folder]), re.IGNORECASE), names[folder]) for folder in longest_first]
    return rules + [(re.compile(_cut(home), re.IGNORECASE), "~") for home in sorted(homes)]


def _forms(folder: Any) -> set[Path]:
    """The ways one folder is written. One like ``/app`` is left alone: it names nobody, and it could be an address of a service."""
    if not folder:
        return set()
    path = Path(folder)
    paths = {path, Path(os.path.realpath(path))}
    paths |= {Path("/", *one.parts[2:]) for one in paths if one.parts[:2] == ("/", "private")}         # a Mac's other name for /tmp and /var
    forms = {Path(unicodedata.normalize(kind, str(one))) for one in paths for kind in ("NFC", "NFD")}
    return {form for form in forms if form.is_absolute() and len(form.parts) >= 3}


def _written(name: str) -> list[str]:
    """Each character of a name in every way a text may show it: plain, in a URL, or escaped by ``ascii`` or JSON."""
    return ["(?:" + "|".join(sorted({re.escape(form) for form in (char, quote(char), ascii(char)[1:-1], f"\\u{ord(char):04x}")})) + ")"
            if not (char.isascii() and (char.isalnum() or char in "_.-")) else re.escape(char) for char in name]


def _parts(folder: Path) -> list[list[str]]:
    drive = folder.drive.strip("\\/")
    return ([_written(drive)] if drive else []) + [_written(part) for part in folder.parts[1:]]


def _joined(parts: list[list[str]]) -> str:
    return (_BREAK + _BETWEEN + _BREAK).join(_BREAK.join(part) for part in parts)


def _start(folder: Path) -> str:
    return r"(?:file:(?://localhost)?)?" + ("" if folder.drive else rf"(?<![\\/])(?<!%2F)(?<!%5C){_SLASH}+(?:['\"], ?['\"])?{_BREAK}")


def _whole(folder: Path, name: str) -> str:
    before = "" if name == "~" else r"(?<![\w)-])"     # a copy of the home folder elsewhere still names the user
    return before + _start(folder) + _joined(_parts(folder)) + rf"(?:(?P<more>{_BREAK}{_BETWEEN})|(?![\w-]|\.\w))"


def _cut(home: Path) -> str:
    """The home folder in a text that was cut inside it: its beginning and ``...``, or ``...`` and its end."""
    *above, last = _parts(home)
    first = ""
    for char in reversed(last[1:-1]):
        first = f"(?:{char}{first})?"
    head = _start(home) + "".join(_BREAK.join(part) + _BETWEEN for part in above) + last[0] + first + r"(?P<cut>\.\.\.)"
    flat = [char for part in above for char in [*part, _BETWEEN]] + last
    tails = "|".join("".join(flat[number:]) for number in range(1, len(flat) - 2))          # two letters name nobody
    return rf"{head}|(?P<tail>\.\.\.(?:{_BETWEEN})?(?:{tails})(?={_SLASH}))"


__all__ = ["Folders", "from_home"]
