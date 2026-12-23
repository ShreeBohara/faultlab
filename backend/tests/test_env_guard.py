"""The test process never reads the project's real .env (September 28 review finding) and never starts the real
Claude Code program (December 21 review finding: it runs on the owner's subscription).

The conftest audit hooks refuse the open or the start before it happens. These checks raise the
audit events directly with sys.audit, so no real file is opened and no real program is started.
"""
import asyncio
from pathlib import Path
import subprocess
import sys

import pytest

from app.config import ROOT_ENV_PATH, Settings

REAL_ENV = Path(__file__).resolve().parents[2] / '.env'


def test_the_guarded_path_is_the_one_settings_would_read():
    assert REAL_ENV == ROOT_ENV_PATH.resolve()


@pytest.mark.parametrize('target', [str(REAL_ENV), REAL_ENV, bytes(REAL_ENV)])
def test_opening_the_real_env_is_refused_before_anything_is_read(target):
    with pytest.raises(PermissionError, match='must not read the project .env'):
        sys.audit('open', target, 'r', 0)


def test_other_env_files_are_unaffected(tmp_path, monkeypatch):
    monkeypatch.delenv('WANDB_ENTITY', raising=False)
    other = tmp_path / '.env'
    other.write_text('WANDB_ENTITY=temporary-test-entity\n')
    sys.audit('open', str(other), 'r', 0)
    assert Settings.from_env(env_path=other).wandb_entity == 'temporary-test-entity'


def test_the_offline_simulator_needs_no_environment_settings(tmp_path):
    from fastapi.testclient import TestClient
    from app.simulator.main import create_app
    with TestClient(create_app(database_dir=tmp_path, control_token='guard-test', settings=Settings())) as client:
        assert client.get('/health').json()['service'] == 'faultlab-simulator'


def executable(path):
    path.write_text('#!/bin/sh\necho fake\n')
    path.chmod(0o755)
    return path


@pytest.mark.parametrize('program,argv', [
    ('claude', ['claude', '-p']),
    ('/opt/homebrew/bin/claude', ['/opt/homebrew/bin/claude']),
    (Path('/Applications/x/claude'), None),
    (b'/usr/local/bin/claude', [b'/usr/local/bin/claude']),
    ('/usr/bin/env', ['claude']),
])
def test_starting_a_claude_outside_the_tests_folder_is_refused(program, argv):
    with pytest.raises(PermissionError, match='must not start the real Claude Code program'):
        sys.audit('subprocess.Popen', program, argv, None, {'PATH': '/nowhere'})


def test_a_claude_found_on_the_path_or_behind_a_link_is_refused_too(tmp_path, monkeypatch):
    outside = Path(__file__).resolve()                       # any real file outside the tests' folder will do
    (tmp_path / 'claude').symlink_to(outside)
    monkeypatch.setenv('PATH', str(tmp_path))
    for start in (lambda: subprocess.Popen(['claude']), lambda: subprocess.Popen([str(tmp_path / 'claude')]),
                  lambda: asyncio.run(asyncio.create_subprocess_exec(str(tmp_path / 'claude')))):
        with pytest.raises(PermissionError, match='must not start the real Claude Code program'):
            start()


def test_a_fake_claude_in_the_tests_folder_and_every_other_program_still_start(tmp_path):
    fake = executable(tmp_path / 'claude')
    assert subprocess.run([str(fake)], capture_output=True, text=True).stdout == 'fake\n'
    assert subprocess.run([sys.executable, '-c', 'print("claude")'], capture_output=True, text=True).stdout == 'claude\n'
