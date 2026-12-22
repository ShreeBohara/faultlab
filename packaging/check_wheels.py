"""Check what is inside the two built wheels and their source archives, without installing or importing them.

    python packaging/check_wheels.py DIST_DIR [--unpack DIR]

Standard library only. Every problem is printed; the exit status is 1 if there is one. ``--unpack`` leaves the
unpacked wheels in a new directory, for a secret scanner. The orders checker is hashed and compared as bytes and never
shown.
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
CHECKERS = {  # checker in the wheel -> the pack that pins its sha256
    PRIVATE + "referee/checks.py": "faultlab/packs/orders/pack.py",
    "taskpacks/bookings_move_with_hold/checks.py": "faultlab/packs/bookings/pack.py",
}
DATA_FILES = {"taskpacks/bookings_move_with_hold/cases/development.json"}
TOP_LEVEL = {"faultlab": {"faultlab", "taskpacks"}, "effectsafe": {"effectsafe"}}
FORBIDDEN_PARTS = {"app", "artifacts", "audit", "backend", "tests", "heldout2", "research"}
SECRETS = re.compile(rb"sk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{30,}"
                     rb"|xox[abprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")
EMAIL = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")


def digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def constant(source: bytes, name: str):
    """A module-level constant read from source text, so nothing is imported."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError(f"no constant {name}")


def check_wheel(name: str, files: dict[str, bytes]) -> list[str]:
    problems = []
    info = next((path.split("/")[0] for path in files if path.endswith(".dist-info/METADATA")), None)
    if info is None:
        return [f"{name}: no metadata"]
    for path, data in files.items():
        parts = path.split("/")
        if parts[0] == info:
            continue
        if parts[0] not in TOP_LEVEL[name]:
            problems.append(f"{name}: unexpected top-level {parts[0]} ({path})")
        if FORBIDDEN_PARTS & set(parts) or any(part.startswith(".env") for part in parts):
            problems.append(f"{name}: {path} must not ship")
        if not path.endswith(".py") and path not in DATA_FILES:
            problems.append(f"{name}: unexpected file {path}")
    for path, data in files.items():
        if SECRETS.search(data):
            problems.append(f"{name}: {path} holds something shaped like a credential")
    metadata = BytesParser().parsebytes(files[f"{info}/METADATA"])
    if EMAIL.search(files[f"{info}/METADATA"]):
        problems.append(f"{name}: the metadata holds an email address")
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


def check_archive(name: str, paths: list[str]) -> list[str]:
    """A source archive may hold the three orders files at their repository paths, and nothing else that must not ship."""
    allowed = set(COPIES.values()) if name == "faultlab" else set()
    present = allowed & set(paths)
    problems = [f"{name} source archive: {path} is missing" for path in sorted(allowed - present)]
    return problems + [f"{name} source archive: {path} must not ship" for path in paths if path not in allowed
                       and (FORBIDDEN_PARTS & set(path.split("/")) or any(part.startswith(".env") for part in path.split("/")))]


def archive_paths(dist: Path, name: str) -> list[str]:
    archives = sorted(dist.glob(f"{name}-*.tar.gz"))
    if len(archives) != 1:
        raise SystemExit(f"Expected one {name} source archive in {dist}, found {len(archives)}")
    with tarfile.open(archives[0]) as archive:
        return [item.name.split("/", 1)[1] for item in archive.getmembers() if item.isfile()]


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
    problems = [problem for name, files in wheels.items() for problem in check_wheel(name, files)]
    problems += check_faultlab(wheels["faultlab"], constant(wheels["effectsafe"]["effectsafe/__init__.py"], "__version__"))
    problems += [problem for name in TOP_LEVEL for problem in check_archive(name, archive_paths(args.dist, name))]
    if args.unpack is not None:
        for files in wheels.values():
            for path, data in files.items():
                target = args.unpack / path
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
