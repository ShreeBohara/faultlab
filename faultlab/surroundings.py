"""Where this FaultLab runs: in a checkout or an install, and whether Python finds FaultLab's own packages.

It imports only the standard library. The adapters use it, and the record of an agent's code follows their imports, so an import
of the command line or the report here would make a new word on a page look like a new agent.
"""

from importlib import metadata
from importlib.util import find_spec
from pathlib import Path


def in_repository() -> bool:
    """Whether this is a checkout with its own ``backend/`` beside the package. An installed FaultLab has none."""
    return (Path(__file__).resolve().parents[1] / "backend" / "app" / "providers" / "admission.py").is_file()


def foreign_package() -> str | None:
    """One sentence when Python would import another ``taskpacks`` or ``effectsafe`` than FaultLab's own, or None.

    Both hold parts of the tasks and their checks. With a folder of the same name in the user's project, a trial would be run
    or scored by code that is not ours. Nothing is imported here.
    """
    beside = Path(__file__).resolve().parents[1]
    for name in ("effectsafe", "taskpacks"):
        ours = [beside / name / "__init__.py"]
        if name == "effectsafe":                       # a package of its own, so pip may have put it in another folder
            try:
                ours.append(Path(metadata.distribution(name).locate_file(f"{name}/__init__.py")).resolve())
            except metadata.PackageNotFoundError:
                pass
        try:
            spec = find_spec(name)
        except ValueError:                             # a module of that name without a spec: made by hand, so not ours
            spec = None
            found = f"a module {name!r} that was made in this program"
        else:
            found = str(Path(spec.origin).resolve()) if spec and spec.origin else "a folder without an __init__.py" if spec else None
        if found is None:
            return f"FaultLab's own package {name!r} is missing. Install FaultLab again"
        if found not in {str(path) for path in ours}:
            return (f"Python finds another package named {name!r} before FaultLab's own: {found}. FaultLab does not run with it. "
                    "Rename that folder, or start FaultLab from another folder")
    return None
