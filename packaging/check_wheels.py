"""Check what is inside the two built wheels and their source archives, without installing or importing them.

    python packaging/check_wheels.py DIST_DIR [--unpack DIR]

Standard library only. Every problem is printed; the exit status is 1 if there is one. ``--unpack`` leaves all four
unpacked in a new directory, for a secret scanner. Every file is searched for private content; a hit names the file and
the rule, never the text, because one of the files is the orders checker, which is not to be shown.
"""

from __future__ import annotations

import argparse
import ast
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path
import re
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PRIVATE = "faultlab/referee/_orders_checks/"
# Path in the wheel -> the one copy in the repository. Exactly these three files may come from backend/.
COPIES = {
    PRIVATE + "contracts/models.py": "backend/app/contracts/models.py",
    PRIVATE + "contracts/task_text.py": "backend/app/contracts/task_text.py",
    PRIVATE + "referee/checks.py": "backend/app/referee/checks.py",
}
LOADER = "faultlab/referee/legacy.py"          # pins all three copies in PACKAGED_DIGESTS and refuses any other
CHECKERS = {  # checker in the wheel -> the pack that pins its sha256
    PRIVATE + "referee/checks.py": "faultlab/packs/orders/pack.py",
    "taskpacks/bookings_move_with_hold/checks.py": "faultlab/packs/bookings/pack.py",
}
# The only files of a source archive that are not Python.
SOURCE_FILES = {"faultlab": {".gitignore", "LICENSE", "PKG-INFO", "pyproject.toml", "packaging/pypi-faultlab.md"},
                "effectsafe": {".gitignore", "LICENSE", "PKG-INFO", "pyproject.toml"}}
TOP_LEVEL = {"faultlab": {"faultlab", "taskpacks"}, "effectsafe": {"effectsafe"}}
FORBIDDEN_PARTS = {"app", "artifacts", "audit", "backend", "tests", "heldout2", "research"}
PRIVATE_CONTENT = {  # rule -> what no released file may hold
    "something shaped like a credential": re.compile(
        rb"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,}"
        rb"|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[A-Za-z0-9_-]{35}|\bhf_[A-Za-z0-9]{30,}|\bpypi-[A-Za-z0-9_-]{30,}"
        rb"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        rb"|(?i:(?:api[_-]?key|secret|token|passw(?:or)?d)\w*[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_+/=.-]{16,}[\"'])"),
    "an email address": re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"),
    "a folder on somebody's computer": re.compile(
        rb"/(?:Users|home)/[A-Za-z0-9._-]+|(?i:\b[a-z]:[\\/]+users[\\/])|/private/(?:tmp|var)/|/var/folders/|FaultLab_(?:Runs|Envs|Backups)"),
}


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def constant(source: bytes, name: str):
    """A module-level constant read from source text, so nothing is imported."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError(f"no constant {name}")


def check_content(archive: str, files: dict[str, bytes]) -> list[str]:
    """Private content in any file, or in its name. Says which file and which rule; never what was found."""
    return [f"{archive}: {path} holds {rule}" for path, data in files.items()
            for rule, pattern in PRIVATE_CONTENT.items() if pattern.search(data) or pattern.search(path.encode())]


def check_wheel(name: str, files: dict[str, bytes]) -> list[str]:
    problems = []
    info = next((path.split("/")[0] for path in files if path.endswith(".dist-info/METADATA")), None)
    if info is None:
        return [f"{name}: no metadata"]
    for path in files:
        parts = path.split("/")
        if parts[0] == info:
            continue
        if parts[0] not in TOP_LEVEL[name]:
            problems.append(f"{name}: unexpected top-level {parts[0]} ({path})")
        if FORBIDDEN_PARTS & set(parts) or any(part.startswith(".env") for part in parts):
            problems.append(f"{name}: {path} must not ship")
        if not path.endswith(".py"):
            problems.append(f"{name}: unexpected file {path}")
    metadata = BytesParser().parsebytes(files[f"{info}/METADATA"])
    expected = {"Name": name, "License-Expression": "Apache-2.0", "License-File": "LICENSE", "Requires-Python": ">=3.12"}
    for key, value in expected.items():
        if metadata[key] != value:
            problems.append(f"{name}: {key} is {metadata[key]!r}, not {value!r}")
    if files.get(f"{info}/licenses/LICENSE") != (ROOT / "LICENSE").read_bytes():
        problems.append(f"{name}: the licence file is missing or differs from the repository's")
    if not any("https://github.com/ShreeBohara/faultlab" in url for url in metadata.get_all("Project-URL", [])):
        problems.append(f"{name}: no link to the GitHub repository")
    if metadata["Version"] != constant(files[f"{name}/__init__.py"], "__version__"):
        problems.append(f"{name}: the metadata version is not {name}.__version__")
    return problems


def check_faultlab(files: dict[str, bytes], effectsafe_version: str) -> list[str]:
    problems = []
    pins = constant((ROOT / LOADER).read_bytes(), "PACKAGED_DIGESTS")
    if {PRIVATE + path for path in pins} != set(COPIES) or constant(files[LOADER], "PACKAGED_DIGESTS") != pins:
        problems.append(f"faultlab: {LOADER} in the wheel does not pin the three copied files")
    for path, pinned in pins.items():
        if digest(files.get(PRIVATE + path, b"")) != pinned:
            problems.append(f"faultlab: the sha256 of {PRIVATE}{path} is not the pinned {pinned}")
    for path, source in COPIES.items():
        if files.get(path) != (ROOT / source).read_bytes():
            problems.append(f"faultlab: {path} is missing or is not a byte-for-byte copy of {source}")
    for path in files:
        if path.startswith(PRIVATE) and path not in COPIES and files[path] != (
                ROOT / "packaging/orders_checks" / path.removeprefix(PRIVATE)).read_bytes():
            problems.append(f"faultlab: {path} differs from packaging/orders_checks")
    for path, pack in CHECKERS.items():
        pinned = constant((ROOT / pack).read_bytes(), "CHECKER_DIGEST")
        if path not in files or digest(files[path]) != pinned:
            problems.append(f"faultlab: the sha256 of {path} is not the pinned {pinned}")
        if constant(files[pack], "CHECKER_DIGEST") != pinned:
            problems.append(f"faultlab: {pack} in the wheel pins another checker")
    metadata = BytesParser().parsebytes(next(data for path, data in files.items() if path.endswith(".dist-info/METADATA")))
    if f"effectsafe=={effectsafe_version}" not in metadata.get_all("Requires-Dist", []):
        problems.append(f"faultlab: does not depend on effectsafe=={effectsafe_version} exactly")
    return problems


def check_archive(name: str, paths) -> list[str]:
    """A source archive may hold the three orders files at their repository paths, and nothing else that must not ship."""
    allowed = set(COPIES.values()) if name == "faultlab" else set()
    problems = [f"{name} source archive: {path} is missing" for path in sorted(allowed - set(paths))]
    for path in paths:
        parts = path.split("/")
        if path not in allowed and (FORBIDDEN_PARTS & set(parts) or any(part.startswith(".env") for part in parts)):
            problems.append(f"{name} source archive: {path} must not ship")
        elif not path.endswith(".py") and path not in SOURCE_FILES[name]:
            problems.append(f"{name} source archive: unexpected file {path}")
    return problems


def read_archive(dist: Path, name: str) -> dict[str, bytes]:
    archives = sorted(dist.glob(f"{name}-*.tar.gz"))
    if len(archives) != 1:
        raise SystemExit(f"Expected one {name} source archive in {dist}, found {len(archives)}")
    with tarfile.open(archives[0]) as archive:
        return {item.name.split("/", 1)[1]: archive.extractfile(item).read() for item in archive.getmembers() if item.isfile()}


def read(dist: Path, name: str) -> dict[str, bytes]:
    wheels = sorted(dist.glob(f"{name}-*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"Expected one {name} wheel in {dist}, found {len(wheels)}")
    with zipfile.ZipFile(wheels[0]) as archive:
        return {item.filename: archive.read(item) for item in archive.infolist() if not item.is_dir()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dist", type=Path)
    parser.add_argument("--unpack", type=Path, default=None)
    args = parser.parse_args()
    wheels = {name: read(args.dist, name) for name in TOP_LEVEL}
    sources = {name: read_archive(args.dist, name) for name in TOP_LEVEL}
    problems = [problem for name, files in wheels.items() for problem in check_wheel(name, files)]
    problems += check_faultlab(wheels["faultlab"], constant(wheels["effectsafe"]["effectsafe/__init__.py"], "__version__"))
    problems += [problem for name, files in sources.items() for problem in check_archive(name, files)]
    archives = {f"{name} {kind}": files for kind, group in (("wheel", wheels), ("source archive", sources)) for name, files in group.items()}
    problems += [problem for archive, files in archives.items() for problem in check_content(archive, files)]
    if args.unpack is not None:
        for archive, files in archives.items():
            for path, data in files.items():
                target = args.unpack / archive.replace(" ", "-") / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    for problem in problems:
        print(f"PROBLEM  {problem}")
    for name, files in wheels.items():
        folders: dict[str, int] = {}
        for path in files:
            folder = path.rsplit("/", 1)[0]
            folders[folder] = folders.get(folder, 0) + 1
        print(f"{name}: {len(files)} files: " + ", ".join(f"{folder} {count}" for folder, count in sorted(folders.items())))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
