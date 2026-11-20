"""The locked environment covers the direct pins and their dependencies.

CI installs only backend/requirements.lock. From 2026-10-25 to 2026-11-20, claude-agent-sdk was pinned in
requirements.txt but missing from the lock, together with five packages it needs, so GitHub CI could not
import four test modules while every Mac that had the package installed passed.
"""
import re
from importlib import metadata
from pathlib import Path

from packaging.markers import default_environment
from packaging.requirements import Requirement

BACKEND = Path(__file__).resolve().parents[1]


def _name(text):
    return re.sub(r"[-_.]+", "-", text).lower()


def pins(text):
    """name -> version for each `name==version` line; comments and blank lines are skipped."""
    found = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            requirement = Requirement(line)
            (spec,) = requirement.specifier
            assert spec.operator == "==", line
            found[_name(requirement.name)] = spec.version
    return found


def lock_problems(direct_text, lock_text):
    direct, lock = pins(direct_text), pins(lock_text)
    return sorted(f"{name}=={version}: " + ("missing from the lock" if name not in lock else f"the lock has {lock[name]}")
                  for name, version in direct.items() if lock.get(name) != version)


def unlocked_dependencies(lock):
    """Requirements of locked packages (installed metadata, this platform, extras followed) that the lock omits."""
    environment, missing, seen = default_environment(), set(), set()
    todo = [(name, "") for name in lock]
    while todo:
        name, extra = todo.pop()
        if (name, extra) in seen:
            continue
        seen.add((name, extra))
        for line in metadata.requires(name) or []:
            requirement = Requirement(line)
            if requirement.marker and not requirement.marker.evaluate({**environment, "extra": extra}):
                continue
            dependency = _name(requirement.name)
            if dependency not in lock:
                missing.add(f"{name} needs {dependency}")
            todo.extend((dependency, wanted) for wanted in requirement.extras)
    return sorted(missing)


def test_every_direct_pin_is_in_the_lock_at_the_same_version():
    assert lock_problems((BACKEND / "requirements.txt").read_text(), (BACKEND / "requirements.lock").read_text()) == []


def test_every_dependency_of_a_locked_package_is_locked():
    assert unlocked_dependencies(pins((BACKEND / "requirements.lock").read_text())) == []


def test_the_checks_report_the_october_gap():
    assert lock_problems("fastapi==0.141.1\nclaude-agent-sdk==0.2.174\n", "fastapi==0.141.1\n") == [
        "claude-agent-sdk==0.2.174: missing from the lock"]
    assert lock_problems("Claude_Agent.SDK==0.2.174\nopenai==3.13.0\n", "claude-agent-sdk==0.2.174\nopenai==3.12.0\n") == [
        "openai==3.13.0: the lock has 3.12.0"]
    locked = pins((BACKEND / "requirements.lock").read_text())
    without_mcp = {name: version for name, version in locked.items() if name != "mcp"}
    assert "claude-agent-sdk needs mcp" in unlocked_dependencies(without_mcp)
