"""Read a trial store without changing a byte of it, and take text from it that is safe to show.

``TrialStore`` is for writing: opening one creates a missing file, adds tables and switches the journal mode. A reader must not do
that to evidence. The records come out as plain dictionaries and are checked against their own seals, not against today's
models, so a store written before a schema change can still be read.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import unicodedata

from faultlab.core.canonical import content_hash

_DAMAGED = (ValueError, KeyError, TypeError, AttributeError)           # what reading spoiled JSON can end with
NEEDED = {"attempts", "batches", "envelopes", "plans"}


class NotAStore(ValueError):
    """The path holds no trial store that can be read; the message says why in one sentence."""


def store_problem(path) -> str | None:
    """Why ``path`` cannot hold a trial store, or None. A file that does not exist, or is empty, can become one."""
    path = Path(path)
    if path.is_dir():
        return f"{path} is a folder. Name a file for the trial store, such as {path / 'trials.sqlite3'}"
    try:
        if not path.exists() or path.stat().st_size == 0:
            blocked = next((parent for parent in path.parents if parent.exists() and not parent.is_dir()), None)
            return f"{path} cannot be created, because {blocked} is a file" if blocked else None
        with _open(path) as db:
            tables = _tables(db)
    except NotAStore as error:
        return str(error)
    except OSError as error:
        return f"{path} cannot be read: {error.strerror or error}"
    return None if NEEDED <= tables else f"{path} is a database, but not a FaultLab trial store"


def _tables(db: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


@contextmanager
def _open(path: Path):
    """The store, opened so that nothing on disk changes, not even its side files.

    A store that was closed is one file. If a run is using it, or was killed, its newest records are in the ``-wal`` file: then
    both are copied and the copy is read. The copy is taken again when the store changed meanwhile.
    """
    with tempfile.TemporaryDirectory(prefix="faultlab-") as folder:
        wal = Path(f"{path}-wal")
        source = _copy(path, wal, Path(folder)) if wal.exists() and wal.stat().st_size else path
        try:
            how = "mode=ro&immutable=1" if source == path else "mode=rw"
            with closing(sqlite3.connect(f"{source.resolve().as_uri()}?{how}", uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute("SELECT count(*) FROM sqlite_master").fetchone()
                yield db
        except NotAStore:
            raise
        except sqlite3.DatabaseError as error:
            raise NotAStore(f"{path} is not a trial store, or it is damaged ({error})") from error
        except _DAMAGED as error:                      # the file is a database, but what stands in it is no record
            raise NotAStore(f"{path} is damaged: a record in it cannot be read ({type(error).__name__})") from error


@contextmanager
def copy_of(path):
    """The path of a copy of the store, for code that opens a store to write. The store itself and its side files stay as they are."""
    with tempfile.TemporaryDirectory(prefix="faultlab-") as folder:
        yield _copy(Path(path), Path(f"{path}-wal"), Path(folder))


def _copy(path: Path, wal: Path, folder: Path) -> Path:
    copy, copied_wal = folder / "copy.sqlite3", folder / "copy.sqlite3-wal"
    for _ in range(20):
        before = _state(path, wal)
        shutil.copyfile(path, copy)
        copied_wal.unlink(missing_ok=True)
        if wal.exists():
            shutil.copyfile(wal, copied_wal)
        if before == _state(path, wal):
            return copy
    raise NotAStore(f"{path} is being written right now. Try again when the run has ended")


def same_file(one, other) -> bool:
    """Whether two paths lead to one file: by its name, by a link of any kind, or by another spelling where case does not count."""
    one, other = Path(one), Path(other)
    if one.exists() and other.exists():
        return one.samefile(other)
    return str(one.resolve()).casefold() == str(other.resolve()).casefold()


def _state(*paths: Path) -> list:
    return [(p.stat().st_size, p.stat().st_mtime_ns) if p.exists() else None for p in paths]


class Records:
    """Everything a report needs from one batch: the batch, its attempts in order, their plans and sealed envelopes."""

    def __init__(self, batch: dict | None, others: list[str], attempts: list[dict], plans: dict[str, dict], envelopes: dict[str, dict]):
        self.batch, self.others, self.attempts, self.plans, self.envelopes = batch, others, attempts, plans, envelopes


def read_store(path, batch_id: str | None = None) -> Records:
    """The records of one batch: the one named, or the last one in the store. ``others`` names the rest."""
    path = Path(path)
    if not path.exists():
        raise NotAStore(f"There is no trial store at {path}")
    if problem := store_problem(path):
        raise NotAStore(problem)
    if path.stat().st_size == 0:
        raise NotAStore(f"{path} is empty: no run has written to it")
    with _open(path) as db:
        batches = [json.loads(row["value"]) for row in db.execute("SELECT value FROM batches ORDER BY rowid")]
        known = [batch["batch_id"] for batch in batches]
        if batch_id is not None and batch_id not in known:
            raise NotAStore(f"{path} holds no batch {batch_id}. It holds: {', '.join(known) or 'none'}")
        chosen = next((b for b in batches if b["batch_id"] == batch_id), batches[-1] if batches else None)
        where, values = ("WHERE batch_id=?", (chosen["batch_id"],)) if chosen else ("", ())
        rows = db.execute(f"SELECT attempt_id, value FROM attempts {where} ORDER BY position, rowid", values).fetchall()
        attempts = [json.loads(row["value"]) for row in rows]
        if [attempt["attempt_id"] for attempt in attempts] != [row["attempt_id"] for row in rows]:
            raise NotAStore(f"{path} is damaged: a trial in it has two names")
        if not attempts:
            raise NotAStore(f"{path} holds no trials")
        plans = {row["plan_hash"]: json.loads(row["value"]) for row in db.execute("SELECT plan_hash, value FROM plans")}
        if any(content_hash(plans[attempt["plan_hash"]]) != attempt["plan_hash"] for attempt in attempts):
            raise NotAStore(f"{path} is damaged: a plan in it is not the one that was written")
        envelopes = {}
        for attempt in attempts:
            row = db.execute("SELECT value, digest FROM envelopes WHERE attempt_id=?", (attempt["attempt_id"],)).fetchone()
            if row is not None:
                envelopes[attempt["attempt_id"]] = _sealed(json.loads(row["value"]), row["digest"], path)
    return Records(chosen, [known_id for known_id in known if chosen and known_id != chosen["batch_id"]], attempts, plans, envelopes)


def records_of(store, batch_id: str) -> Records:
    """The same records from a ``TrialStore`` that is open, for a run that has just ended."""
    attempts = [attempt.model_dump(mode="json") for attempt in store.attempts(batch_id=batch_id)]
    plans = {name: store.plan(name).model_dump(mode="json") for name in {attempt["plan_hash"] for attempt in attempts}}
    envelopes = {envelope.attempt.attempt_id: envelope.model_dump(mode="json") for envelope in store.envelopes(batch_id=batch_id)}
    return Records(store.batch(batch_id), [], attempts, plans, envelopes)


def _sealed(envelope: dict, recorded: str, path: Path) -> dict:
    body = {key: value for key, value in envelope.items() if key != "digest"}
    if not content_hash(body) == envelope.get("digest") == recorded:
        name = envelope.get("attempt", {}).get("attempt_id")
        raise NotAStore(f"{path}: the record of {name} was changed after it was sealed, so no report is made from it")
    return envelope


# -- text from a record --------------------------------------------------------------------------------

_PART = r"[^/\\\s'\"`:,;()<>|]+"
_WORD = _PART.replace("|]", "|.]")                       # a folder's name may hold spaces; after a dot a space ends the path
_BODY = rf"(?:(?:{_WORD}(?: {_WORD})+|{_PART})[/\\]+)*(?:{_PART})?"
_PATH = re.compile(rf"(?P<home>(?:(?<![A-Za-z])[A-Za-z]:)?[/\\]+(?:Users|home)[/\\]+{_PART}|/root(?![\w-]))(?P<below>(?:[/\\]+{_BODY})?)"
                   rf"|(?<![\w:/\\.~…])(?P<root>~|[A-Za-z]:)?[/\\]+(?P<rest>{_BODY})")     # not inside a word or a web address
_QUOTED = re.compile(r"(?P<quote>['\"])(?P<path>(?:~?/|[A-Za-z]:\\)[^'\"\n]*)(?P=quote)")


def short_paths(text: str) -> str:
    """No folder of anybody's computer: a file below somebody's home becomes ``~/…/tools.py``, any other full path ``…/tools.py``.

    It does not ask where this computer's home or project is, so the same store gives the same text everywhere.
    """
    def short(match: re.Match) -> str:
        at_home = match["home"] or match["root"] == "~"
        names = [name for name in re.split(r"[/\\]+", match["below"] if match["home"] else match["rest"]) if name]
        if at_home:
            return "/".join(["~", *(["…"] if len(names) > 1 else []), *names[-1:]])
        return f"…/{names[-1]}" if len(names) > 1 or (names and match["root"]) else match[0]

    def whole(match: re.Match) -> str:                 # in quotes the end is known, so the last name may hold spaces too
        *folders, name = re.split(r"[/\\]+", match["path"])
        shortened = _PATH.sub(short, "/".join([*folders, "x"]))
        return f"{match['quote']}{shortened[:-1]}{name}{match['quote']}" if shortened.endswith("/x") else match[0]

    return _PATH.sub(short, _QUOTED.sub(whole, text))


def one_line(text: str) -> str:
    """The text without line breaks and without hidden, direction-changing or control characters: safe to print on a terminal."""
    return " ".join("".join(" " if c.isspace() else c for c in text if c.isspace() or unicodedata.category(c)[0] != "C").split())


def quote(value, limit: int = 200) -> str:
    """A value from a record as one short line in backticks.

    Inside backticks Markdown takes nothing as markup and HTML stays text. The value cannot leave them: it holds no backtick, no
    line break, no table bar and no hidden or direction-changing character.
    """
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    text = one_line(short_paths(text)).replace("`", "'").replace("|", "¦")
    return f"`{text if len(text) <= limit else text[:limit - 1] + '…'}`" if text else "(empty)"


__all__ = ["NotAStore", "Records", "copy_of", "one_line", "quote", "read_store", "records_of", "same_file", "short_paths", "store_problem"]
