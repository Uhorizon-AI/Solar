"""The router never grants writing on an unbound identity or a changed command."""
import json
import sys

import pytest
import router
import solar_state
from writing_inputs import create_writing_parent


@pytest.fixture
def child(tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv('SOLAR_WORKSPACE', str(workspace))
    monkeypatch.setattr(sys, 'platform', 'darwin')
    with solar_state.session(auto_backup=False) as store:
        parent, token, declarations = create_writing_parent(store, workspace)
        tid = store.materialize_children(parent, declarations, token=token)[0]['id']
        store.task_await(parent, [tid], token=token)
        claim = store.task_claim_detail(tid, 'child')
        assert claim['claimed'], claim
    for key in ('SOLAR_ROUTER_CLAUDE_CMD', 'SOLAR_AI_CLAUDE_CMD'):
        monkeypatch.delenv(key, raising=False)
    return dict(request_id='test', provider='claude', channel='async-task', text='Approved prompt',
                execution=dict(task_id=tid, token=claim['token'], profile='native_write_v1'))


def test_writer_route_revalidates_identity_and_uses_direct_native_route(child, monkeypatch):
    packets = []
    monkeypatch.setattr(router, '_route', lambda raw: packets.append(json.loads(raw)) or {'status': 'success'})
    assert router._writing_route(child)['status'] == 'success'
    assert 'execution' not in packets[0]
    assert packets[0]['provider'] == 'claude'
    assert packets[0]['mode'] == 'direct_only'
    assert packets[0]['text'] == 'Update product report.'
    assert 'state_home' not in packets[0]


@pytest.mark.parametrize('bad', ['token', 'provider', 'grant', 'override', 'legacy-override', 'channel', 'parent-cancel'])
def test_writer_refuses_before_native_launch(child, monkeypatch, bad):
    if bad == 'token':
        child['execution']['token'] = 'wrong'
    elif bad == 'provider':
        child['provider'] = 'codex'
    elif bad == 'grant':
        child['state_home'] = {'skill': 'expenses'}
    elif bad in ('override', 'legacy-override'):
        monkeypatch.setenv('SOLAR_ROUTER_CLAUDE_CMD' if bad == 'override' else 'SOLAR_AI_CLAUDE_CMD', 'claude --dangerously-skip-permissions')
    elif bad == 'channel':
        child['channel'] = 'app'
    else:
        with solar_state.session(auto_backup=False) as store:
            store.cancellation_request(store.task_field(child['execution']['task_id'], 'parent_task_id'))
    monkeypatch.setattr(router, '_route', lambda _: pytest.fail('must not launch native writer'))
    result = router._writing_route(child)
    assert result['status'] == 'failed' and result['error_code'] == 'subtask_authorization_required'


def test_public_route_dispatches_writer_with_exact_approved_instructions(child, monkeypatch):
    seen = []
    def run(provider, prompt, *args):
        seen.append((provider, prompt, args))
        return 'Report updated.', provider
    monkeypatch.setattr(router, 'run_strict_provider', run)
    child['session_id'] = 'writing-child'
    child['user_id'] = 'solar-async-tasks'
    child['text'] = 'UNAPPROVED_INSTRUCTION_SENTINEL'
    result = router.route(json.dumps(child))
    assert result['status'] == 'success', result
    assert len(seen) == 1 and seen[0][0] == 'claude'
    assert 'Update product report.' in seen[0][1]
    assert 'UNAPPROVED_INSTRUCTION_SENTINEL' not in seen[0][1]
    assert seen[0][2] == ()
