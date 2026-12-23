"""Order guard, read-only: the order task's identities are unchanged, this phase added nothing under
backend/, contracts/, audit/, frontend/, scripts/ or docs/, and the pack stays standalone."""
import ast
import json
import os
import sys
from pathlib import Path

import pytest

from taskpacks.bookings_move_with_hold import order_guard, table

ROOT = Path(__file__).resolve().parents[3]
PACK = Path(__file__).resolve().parents[1]
STDLIB = set(sys.stdlib_module_names)


def test_order_task_identities_are_unchanged():
    result = order_guard.guard()
    baseline = json.loads(order_guard.BASELINE_PATH.read_text(encoding='utf-8'))
    assert set(result['order_identities']) == {'service_hash', 'contract_hash', 'scorer_hash', 'interpreter_hash',
                                               'dependency_lock_hash'}
    for name, value in result['order_identities'].items():
        assert value['current'] == baseline['order_identities'][name], name
        assert value['equal'], name
    assert result['all_order_identities_unchanged']
    # The pinned service and contract hashes match backend/tests/simulator/test_entry_point.py.
    assert result['order_identities']['service_hash']['current'].startswith('3ce5bcd2')
    assert result['order_identities']['contract_hash']['current'].startswith('6f9d7783')
    assert result['latest_freeze_file'] is not None
    assert result['passed']


def _freeze(root, where, lock, file_time):
    path = root / 'artifacts' / where
    path.parent.mkdir(parents=True, exist_ok=True)
    fingerprints = {name: 'same' for name in order_guard.ORDER_IDENTITIES} | {'dependency_lock_hash': lock}
    path.write_text(json.dumps({'schema_version': 'faultlab-gate-freeze/v1', 'fingerprints': fingerprints}))
    os.utime(path, (file_time, file_time))
    return path


@pytest.mark.parametrize('file_times', [(1, 2, 3), (3, 2, 1), (5, 5, 5)])
def test_the_newest_freeze_is_the_latest_dated_one_whatever_the_file_times(tmp_path, file_times):
    _freeze(tmp_path, 'zz-undated/gate_freeze/current.json', 'undated', file_times[0])
    newest = _freeze(tmp_path, 'aa-2026-11-20/gate_freeze/current.json', 'new', file_times[1])
    _freeze(tmp_path, 'zz-2026-09-30/builder/gate_freeze/after.json', 'old', file_times[2])
    path, value = order_guard.latest_freeze(tmp_path)
    assert path == newest and value['fingerprints']['dependency_lock_hash'] == 'new'


def test_freezes_of_one_newest_date_must_agree_on_the_order_identities(tmp_path):
    first = _freeze(tmp_path, 'work-2026-11-20/gate_freeze/after.json', 'same', 2)
    _freeze(tmp_path, 'work-2026-11-20/gate_freeze/before.json', 'same', 3)
    assert order_guard.latest_freeze(tmp_path)[0] == first
    _freeze(tmp_path, 'work-2026-11-20/gate_freeze/before.json', 'moved', 1)
    with pytest.raises(RuntimeError, match='disagree on the order identities.*after.json.*before.json'):
        order_guard.latest_freeze(tmp_path)


def test_without_any_freeze_there_is_no_latest_one(tmp_path):
    assert order_guard.latest_freeze(tmp_path) == (None, None)


def test_gate_freeze_output_never_includes_the_sealed_audit_files():
    freeze = order_guard.run_gate_freeze()
    assert freeze['schema_version'] == 'faultlab-gate-freeze/v1'
    assert not set(order_guard.SEALED) & set(freeze['files'])
    assert 'audit/development.json' in freeze['files']


def test_this_phase_added_nothing_under_the_guarded_folders():
    listing = order_guard.listing_check()
    assert listing['hits'] == [] and listing['passed']
    assert set(listing['guarded_dirs']) >= {'backend', 'contracts', 'audit', 'frontend'}


def test_the_listing_check_would_catch_a_pack_file(tmp_path):
    (tmp_path / 'backend' / 'app' / 'taskpacks').mkdir(parents=True)
    (tmp_path / 'contracts').mkdir()
    (tmp_path / 'contracts' / 'bookings_move_with_hold.schema.json').write_text('{}')
    listing = order_guard.listing_check(tmp_path)
    assert listing['hits'] == ['backend/app/taskpacks', 'contracts/bookings_move_with_hold.schema.json']
    assert not listing['passed']


def test_the_pack_is_standalone_standard_library_only():
    """No module imports app.* (or anything outside the standard library and this pack)."""
    for path in sorted(PACK.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            else:
                continue
            for name in names:
                top = name.split('.')[0]
                allowed = top in STDLIB or top == 'taskpacks' or (top in ('pytest', 'conftest') and 'tests' in path.parts)
                assert allowed, f'{path.relative_to(ROOT)} imports {name}'


def test_the_task_text_passes_the_order_task_text_rule():
    # Read-only: the rule's source is executed in a scratch namespace (no import, no bytecode written).
    path = ROOT / 'backend' / 'app' / 'contracts' / 'task_text.py'
    namespace = {'__name__': 'task_text_readonly'}
    exec(compile(path.read_text(encoding='utf-8'), str(path), 'exec'), namespace)
    assert namespace['task_text_problem'](table.TASK_TEXT) is None
    assert namespace['task_text_problem']('   ') is not None
