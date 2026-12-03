"""Provider-facing guidance and the real executor's derived writing path."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import solar_state
from writing_inputs import create_writing_parent

SCRIPTS = Path(__file__).resolve().parents[3] / 'skills/solar-async-tasks/scripts'


@pytest.mark.parametrize('identity', ['SOLAR_TASK_TOKEN', 'SOLAR_TASK_ID', 'legacy-args'])
def test_create_refuses_before_runtime_access(tmp_path, identity):
    runtime = tmp_path / 'must-not-exist'
    env = {**os.environ, 'SOLAR_RUNTIME_ROOT': str(runtime)}
    env.pop('SOLAR_TASK_TOKEN', None)
    env.pop('SOLAR_TASK_ID', None)
    args = ['bash', str(SCRIPTS / 'create.sh')]
    if identity == 'legacy-args':
        args += ['--queued', '--parent-task-id', 'parent', '--subtask-key', 'area']
    else:
        env[identity] = 'test-identity'
    proc = subprocess.run([*args, 'Write report'], env=env, text=True, capture_output=True, timeout=10)
    assert proc.returncode != 0
    assert '<subtasks>' in proc.stderr and 'PermissionError' not in proc.stderr
    assert not runtime.exists()


def test_real_executor_passes_bound_writer_identity_and_returns_only_to_parent(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv('SOLAR_WORKSPACE', str(workspace))
    monkeypatch.setenv('SOLAR_RUNTIME_ROOT', str(tmp_path / 'runtime'))
    monkeypatch.setattr(sys, 'platform', 'darwin')
    from runtime_owner import claim_test_owner
    claim_test_owner(tmp_path / 'runtime', workspace, monkeypatch=monkeypatch)
    with solar_state.cutover(tmp_path / 'runtime') as cut:
        cut.upgrade_schema()
        cut.set_format(solar_state.FORMAT_SQLITE)
    with solar_state.session(auto_backup=False) as store:
        parent, token, declarations = create_writing_parent(store, workspace)
        tid = store.materialize_children(parent, declarations, token=token)[0]['id']
        store.task_await(parent, [tid], token=token)
        claim = store.task_claim_detail(tid, 'executor')
        assert claim['claimed'], claim
    spec = importlib.util.spec_from_file_location('writing_executor', SCRIPTS / 'execute_active.py')
    executor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(executor)
    monkeypatch.setenv('SOLAR_TASK_TOKEN', claim['token'])
    monkeypatch.setenv('SOLAR_TASK_ID', 'stale-parent')
    monkeypatch.setattr(sys, 'argv', ['execute_active.py', tid, str(SCRIPTS / 'execute_active.py')])
    monkeypatch.setattr(executor, '_own_reservation', lambda _: None)
    captured = []
    def call_router(*args, **kwargs):
        assert os.environ['SOLAR_TASK_ID'] == tid
        captured.append(kwargs)
        return dict(status='success', reply_text='<subtasks>inert</subtasks>', provider_used='claude')
    monkeypatch.setattr(executor, 'call_router', call_router)
    monkeypatch.setattr(executor, 'handle_declared_subtasks', lambda *args: pytest.fail('no grandchildren'))
    monkeypatch.setattr(executor, 'record_delivery', lambda *args: pytest.fail('no child delivery'))
    assert executor.main() == 0
    assert captured[0]['execution'] == dict(task_id=tid, token=claim['token'], profile='native_write_v1')
    assert captured[0]['state_home'] is None
