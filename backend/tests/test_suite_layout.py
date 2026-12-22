"""The backend suite is cut into pieces for CI: every test is in exactly one, and CI runs them all.

The marker expressions are read from the real scripts/test.sh, run with a stand-in Python that only prints its arguments.
"""
from pathlib import Path
import shutil
import subprocess

from _pytest.mark import MarkMatcher
from _pytest.mark.expression import Expression
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
PIECES = ('core', 'slow1', 'slow2', 'slow3', 'slow4', 'slow5')
slow, experiment, other = pytest.mark.slow, pytest.mark.experiment, pytest.mark.localhost_http


@pytest.fixture(scope='module')
def expressions(tmp_path_factory):
    repo = tmp_path_factory.mktemp('layout')
    for folder in ('scripts', 'backend', '.venv/bin'):
        (repo / folder).mkdir(parents=True)
    shutil.copy2(ROOT / 'scripts/test.sh', repo / 'scripts/test.sh')
    python = repo / '.venv/bin/python'
    python.write_text('#!/bin/bash\nprintf "ARG %s\\n" "$@"\n')
    python.chmod(0o755)

    def expression(stage):
        out = subprocess.run(['bash', str(repo / 'scripts/test.sh'), stage], capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        arguments = [line[4:] for line in out.stdout.splitlines() if line.startswith('ARG ')]
        # Nothing but the marker expression may choose the tests: no path, no -k, no --deselect.
        assert arguments[:3] == ['-m', 'pytest', '-m'] and len(arguments) == 4, arguments
        return Expression.compile(arguments[3])
    return {stage: expression(stage) for stage in PIECES}


@pytest.mark.parametrize('marks', [
    [], [other], *[[slow(part=part)] for part in range(1, 6)],
    # Mistakes and overlaps must still land in one piece: no part, an unknown part, a file's mark plus a test's own.
    [slow], [slow(part=6)], [slow(part='2')], [slow(1)], [slow(part=4), slow(part=2)], [slow(part=5), slow(part=1)], [slow(part=3), other],
], ids=lambda marks: '+'.join(f'{m.name}{m.args or ""}{m.kwargs or ""}' for m in marks) or 'unmarked')
def test_every_test_is_in_exactly_one_piece(expressions, marks):
    def pieces(selected):
        matcher = MarkMatcher.from_markers([mark.mark for mark in selected])
        return [stage for stage, expression in expressions.items() if expression.evaluate(matcher)]
    assert len(pieces(marks)) == 1
    assert (pieces(marks) == ['core']) == (not any(mark.name == 'slow' for mark in marks))
    assert pieces([*marks, experiment]) == []           # those have their own stage


def test_ci_runs_every_piece_on_every_push():
    workflow = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())
    triggers = workflow[True]                             # YAML 1.1 reads the bare word `on` as true
    assert 'push' in triggers and triggers['push'] is None   # every branch, every path
    job = workflow['jobs']['backend']
    assert sorted(job['strategy']['matrix']['stage']) == sorted(PIECES)
    assert set(job['strategy']['matrix']) == {'stage'}
    assert 'if' not in job and not any('if' in step or 'continue-on-error' in step for step in job['steps'])
    assert './scripts/test.sh ${{ matrix.stage }}' in [step.get('run') for step in job['steps']]
