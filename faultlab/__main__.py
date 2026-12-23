"""The ``faultlab`` command: ``faultlab <subcommand>``, or ``python -m faultlab <subcommand>``."""

import sys

from faultlab.surroundings import foreign_package, in_repository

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
    import sqlite3

    from faultlab.lab import TrialStore
    from faultlab.view.reading import NotAStore, copy_of, one_line, store_problem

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
    try:
        with copy_of(args.path) as copy, TrialStore(copy) as store:            # opening a store changes it, so a copy is opened
            summary = {**store.summary(batch_id=args.batch), "store": args.path}
    except NotAStore as error:
        print(error, file=sys.stderr)
        return 2
    except (ValueError, sqlite3.Error) as error:
        print(f"{args.path} is damaged, or another version of FaultLab wrote it: {one_line(str(error))[:200]}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True))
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
