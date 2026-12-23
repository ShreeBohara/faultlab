"""The ``faultlab`` command: ``faultlab <subcommand>``, or ``python -m faultlab <subcommand>``."""

import sys

HELP = """FaultLab tests AI agents that take actions: faultlab <subcommand> --help

  run       run your own agent (--agent my_agent.py:agent) or a built-in one (--adapter) on a task, and score it
  report    write what happened in a trial store as a readable page: report <trials.sqlite3> [--batch <id>] [--out report.md]
  packs     list the tasks, or print one task's manifest: packs [<pack_id>] [--digest]
  adapters  list the built-in agents
  store     summarise a trial store as JSON: store <trials.sqlite3> [--batch <id>]
  replay    re-run a recorded orders trial from a bundle or store into a fresh world (replay --help)
"""
REPOSITORY_HELP = """
Only in a checkout of the repository:
  study     run a research study on the v2 lab: study repair|unseen-draw|unseen --help; compare saved records: study compare --help
  project   project every episode of a legacy store into trial envelopes
  oracle    score a legacy store with the belief-versus-effect oracle
"""
SCHEMAS_HELP = """  schemas   write the evidence JSON schemas to a directory
"""
REPOSITORY_COMMANDS = ("study", "project", "oracle")   # they read the legacy backend's stores and settings


def in_repository() -> bool:
    """Whether this is a checkout with its own ``backend/`` beside the package. An installed FaultLab has none."""
    from pathlib import Path
    return (Path(__file__).resolve().parents[1] / "backend" / "app" / "providers" / "admission.py").is_file()


def foreign_package() -> str | None:
    """One sentence when Python would import another ``taskpacks`` or ``effectsafe`` than FaultLab's own, or None.

    Both hold parts of the tasks and their checks. With a folder of the same name in the user's project, a trial would be run
    or scored by code that is not ours. Nothing is imported here.
    """
    from importlib import metadata
    from importlib.util import find_spec
    from pathlib import Path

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


def version_text() -> str:
    import platform
    from importlib import metadata
    from pathlib import Path
    import re

    from faultlab import __version__
    beside = Path(__file__).resolve().parents[1] / "effectsafe" / "__init__.py"       # read, not imported: it may be the user's
    match = re.search(r'^__version__ = "([^"]+)"', beside.read_text(encoding="utf-8"), re.M) if beside.is_file() else None
    try:
        effectsafe = match[1] if match else metadata.version("effectsafe")
    except metadata.PackageNotFoundError:
        effectsafe = "not installed"
    return f"faultlab {__version__}, effectsafe {effectsafe}, Python {platform.python_version()}"


def packs_main(argv) -> int:
    import argparse
    import json

    from faultlab.packs import PackError, load_pack, load_packs

    parser = argparse.ArgumentParser(prog="faultlab packs", description="Registered task packs and their manifests")
    parser.add_argument("pack_id", nargs="?", default=None, help="print this pack's manifest as JSON")
    parser.add_argument("--digest", action="store_true", help="with a pack id, print only its manifest digest")
    args = parser.parse_args(argv)
    if args.pack_id is None:
        for pack in load_packs():
            print(f"{pack.pack_id}\tversion {pack.version}\t{len(pack.tools)} tools\t{len(pack.scenarios)} scenarios\t"
                  f"{len(pack.properties.properties)} properties\tdigest {pack.digest()}")
        return 0
    try:
        pack = load_pack(args.pack_id)
    except PackError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(pack.digest() if args.digest else json.dumps(pack.manifest(), indent=2, sort_keys=True))
    return 0


def store_main(argv) -> int:
    import argparse
    import json
    from pathlib import Path

    from faultlab.lab import TrialStore
    from faultlab.view.reading import store_problem

    parser = argparse.ArgumentParser(prog="faultlab store", description="Summarise a v2 trial store (read-only)")
    parser.add_argument("path", help="path to a trials.sqlite3 written by the trial worker")
    parser.add_argument("--batch", default=None, help="restrict the summary to one batch id")
    args = parser.parse_args(argv)
    if not Path(args.path).is_file():
        print(f"No trial store at {args.path}", file=sys.stderr)
        return 2
    if problem := store_problem(args.path):
        print(problem, file=sys.stderr)
        return 2
    with TrialStore(args.path) as store:
        print(json.dumps(store.summary(batch_id=args.batch), indent=2, sort_keys=True))
    return 0


def adapters_main(argv) -> int:
    from faultlab.adapters import load_adapters

    if argv:
        print("faultlab adapters takes no arguments", file=sys.stderr)
        return 2
    for adapter in load_adapters():
        spec = adapter.spec
        print(f"{spec.adapter_id}\tversion {spec.version}\tmodel {spec.model}\tpacks {','.join(spec.packs) or 'any'}\tdigest {adapter.digest}")
    return 0


def replay_main(argv) -> int:
    from faultlab.lab.replay_cli import main as replay
    return replay(argv)


def report_main(argv) -> int:
    from faultlab.report import main as report
    return report(argv)


def study_main(argv) -> int:
    from faultlab.research.cli import main as study
    return study(argv)


def main(argv=None) -> int:
    own_process = argv is None                         # started as a command, so this process ends with it
    argv = list(sys.argv[1:] if own_process else argv)
    commands = {"project": "faultlab.evidence.legacy", "oracle": "faultlab.referee.oracle.__main__", "schemas": "faultlab.evidence.schemas"}
    local = {"packs": packs_main, "store": store_main, "adapters": adapters_main, "run": None, "replay": replay_main,
             "report": report_main, "study": study_main}
    if argv and argv[0] in ("--version", "-V"):
        print(version_text())
        return 0
    known = bool(argv) and (argv[0] in commands or argv[0] in local)
    if not known:
        asked = bool(argv) and argv[0] in ("-h", "--help")
        if argv and not asked:
            print(f"There is no command {argv[0]!r}.\n", file=sys.stderr)
        print((HELP + SCHEMAS_HELP + (REPOSITORY_HELP if in_repository() else "")).strip())
        return 0 if asked else 2
    if argv[0] in REPOSITORY_COMMANDS and not in_repository():
        print(f"'faultlab {argv[0]}' works only in a checkout of the FaultLab repository, not in an installed FaultLab", file=sys.stderr)
        return 2
    if argv[0] != "report" and (problem := foreign_package()):
        print(problem, file=sys.stderr)
        return 2
    if argv[0] == "run":
        from faultlab.lab.cli import main as run
        return run(argv[1:], own_process=own_process)
    if argv[0] in local:
        return local[argv[0]](argv[1:])
    import importlib
    module = importlib.import_module(commands[argv[0]])
    return int(module.main(argv[1:]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
