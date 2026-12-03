"""Bound native children inherit provider selection without conversational state."""
import json
from pathlib import Path
import sys

import pytest
import router
import solar_state
from writing_inputs import create_writing_parent


@pytest.fixture
def child(tmp_path, monkeypatch, request):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv('SOLAR_WORKSPACE', str(workspace))
    monkeypatch.setattr(sys, 'platform', 'darwin')
    options = getattr(request, 'param', {})
    with solar_state.session(auto_backup=False) as store:
        parent, token, declarations = create_writing_parent(store, workspace, **options)
        tid = store.materialize_children(parent, declarations, token=token)[0]['id']
        store.task_await(parent, [tid], token=token)
        claim = store.task_claim_detail(tid, 'child')
        assert claim['claimed'], claim
    for name in solar_state.NATIVE_WRITING_PROVIDERS:
        for prefix in ('SOLAR_ROUTER_', 'SOLAR_AI_'):
            monkeypatch.delenv(f'{prefix}{name.upper()}_CMD', raising=False)
        monkeypatch.setattr(router.PROVIDERS[name], 'get_cwd', lambda: workspace)
    packet = dict(request_id='test', channel='async-task', text='UNAPPROVED_INSTRUCTION_SENTINEL',
                  execution=dict(task_id=tid, token=claim['token'], profile='native_write_v1'))
    if options.get('provider', 'claude'):
        packet['provider'] = options.get('provider', 'claude').strip().lower()
    return packet


def prevent_conversation(monkeypatch):
    for name in ('resolve_jit_context', 'read_system_prompt', 'conversation_context', 'load_continuity',
                 'touch_continuity_channel', 'append_message', 'save_summary', 'maybe_update_continuity_from_summary',
                 'extract_summary_from_output', 'build_prompt'):
        monkeypatch.setattr(router, name, lambda *args, **kwargs: pytest.fail('no conversational inputs or writes'))


def test_public_writer_route_uses_only_approved_definition_and_returns_raw_result(child, monkeypatch):
    seen = []
    output = 'Report updated. <solar_summary>must remain inert</solar_summary>'
    def run(provider, prompt, *args, **kwargs):
        seen.append((provider, prompt, args))
        return output, provider
    monkeypatch.setattr(router, 'run_strict_provider', run)
    prevent_conversation(monkeypatch)
    child.update(session_id='unrelated-chat', user_id='unrelated-user',
                 metadata={'planet': 'other', 'agent': 'unapproved-agent'})
    result = router.route(json.dumps(child))
    assert result['status'] == 'success', result
    assert seen == [('claude', 'Update product report.', ())]
    assert result['reply_text'] == output and result['provider_used'] == 'claude'


@pytest.mark.parametrize('bad', ['token', 'provider', 'grant', 'override', 'legacy-override', 'channel', 'parent-cancel', 'cwd'])
def test_writer_refuses_before_native_launch(child, monkeypatch, tmp_path, bad):
    if bad == 'token':
        child['execution']['token'] = 'wrong'
    elif bad == 'provider':
        child['provider'] = 'codex'
    elif bad == 'grant':
        child['state_home'] = {'skill': 'expenses'}
    elif bad in ('override', 'legacy-override'):
        monkeypatch.setenv('SOLAR_ROUTER_CLAUDE_CMD' if bad == 'override' else 'SOLAR_AI_CLAUDE_CMD',
                           'claude --dangerously-skip-permissions')
    elif bad == 'channel':
        child['channel'] = 'app'
    elif bad == 'cwd':
        monkeypatch.setattr(router.PROVIDERS['claude'], 'get_cwd', lambda: tmp_path)
    else:
        with solar_state.session(auto_backup=False) as store:
            store.cancellation_request(store.task_field(child['execution']['task_id'], 'parent_task_id'))
    monkeypatch.setattr(router, 'run_strict_provider', lambda *args: pytest.fail('must not launch native writer'))
    result = router._writing_route(child)
    assert result['status'] == 'failed' and result['error_code'] == 'subtask_authorization_required'


def test_pinned_parent_does_not_fall_back_when_its_provider_fails(child, monkeypatch):
    attempts = []
    def run(provider, prompt, **kwargs):
        attempts.append(provider)
        raise RuntimeError('client unavailable')
    monkeypatch.setattr(router, 'run_strict_provider', run)
    monkeypatch.setattr(router, '_provider_priority', lambda: pytest.fail('pinned selection has no priority lookup'))
    result = router._writing_route(child)
    assert attempts == ['claude']
    assert result['error_code'] == 'provider_locked_failed'


@pytest.mark.parametrize('child', [dict(provider=None, providers=['claude', 'codex', 'agent'])], indirect=True)
def test_automatic_children_use_runtime_priority_and_try_next_available(child, monkeypatch):
    attempts = []
    monkeypatch.setenv('SOLAR_ROUTER_PROVIDER_PRIORITY', 'codex,agent,claude')
    monkeypatch.setattr(router, '_maybe_migrate_workspace_env_agy', lambda: pytest.fail('no configuration writes'))
    prevent_conversation(monkeypatch)
    def run(provider, prompt, **kwargs):
        attempts.append((provider, prompt))
        if provider == 'codex':
            raise RuntimeError('not installed or no quota')
        return 'Done', provider
    monkeypatch.setattr(router, 'run_strict_provider', run)
    result = router.route(json.dumps(child))
    assert result['status'] == 'success', result
    assert attempts == [('codex', 'Update product report.'), ('agent', 'Update product report.')]
    assert result['provider_used'] == 'agent'
    with solar_state.session(auto_backup=False) as store:
        assert store.task_field(child['execution']['task_id'], 'provider') is None


@pytest.mark.parametrize('child', [dict(provider=None, providers=['claude'])], indirect=True)
def test_runtime_priority_cannot_expand_the_approved_provider_ceiling(child, monkeypatch):
    monkeypatch.setenv('SOLAR_ROUTER_PROVIDER_PRIORITY', 'codex,agy,claude')
    calls = []
    monkeypatch.setattr(router, 'run_strict_provider', lambda provider, prompt, **kwargs: calls.append(provider) or ('Done', provider))
    assert router._writing_route(child)['status'] == 'success'
    assert calls == ['claude']


@pytest.mark.parametrize('child', [dict(provider=None, providers=['codex', 'claude'])], indirect=True)
def test_automatic_route_skips_unverified_command_override(child, monkeypatch):
    monkeypatch.setenv('SOLAR_ROUTER_PROVIDER_PRIORITY', 'codex,claude')
    monkeypatch.setenv('SOLAR_ROUTER_CODEX_CMD', 'codex --dangerously-bypass-approvals-and-sandbox')
    calls = []
    monkeypatch.setattr(router, 'run_strict_provider', lambda provider, prompt, **kwargs: calls.append(provider) or ('Done', provider))
    assert router._writing_route(child)['status'] == 'success'
    assert calls == ['claude']


@pytest.mark.parametrize('child', [dict(provider=None, providers=['codex', 'claude'])], indirect=True)
def test_revocation_between_fallback_attempts_stops_the_next_client(child, monkeypatch):
    monkeypatch.setenv('SOLAR_ROUTER_PROVIDER_PRIORITY', 'codex,claude')
    calls = []
    def run(provider, prompt, **kwargs):
        calls.append(provider)
        with solar_state.session(auto_backup=False) as store:
            store.cancellation_request(store.task_field(child['execution']['task_id'], 'parent_task_id'))
        raise RuntimeError('first client failed')
    monkeypatch.setattr(router, 'run_strict_provider', run)
    result = router._writing_route(child)
    assert result['error_code'] == 'subtask_authorization_required'
    assert calls == ['codex']


@pytest.mark.parametrize('child', [dict(provider=None, providers=['claude'])], indirect=True)
def test_no_approved_candidate_never_launches_another_provider(child, monkeypatch):
    monkeypatch.setenv('SOLAR_ROUTER_PROVIDER_PRIORITY', 'codex,agent')
    monkeypatch.setattr(router, 'run_strict_provider', lambda *args: pytest.fail('no approved candidate'))
    assert router._writing_route(child)['error_code'] == 'subtask_authorization_required'


@pytest.mark.parametrize('child', [dict(provider=name, providers=[name]) for name in ('claude', 'codex', 'agent', 'agy')], indirect=True)
def test_native_writer_launch_preserves_each_clients_existing_sandbox_flags(child, tmp_path, monkeypatch):
    provider = child['provider']
    record = tmp_path / 'argv.json'
    binary = tmp_path / 'native-client-double'
    binary.write_text(f'#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\nPath({str(record)!r}).write_text(json.dumps(sys.argv[1:]))\nprint("Report updated.")\n')
    binary.chmod(0o700)
    adapter = router.PROVIDERS[provider]
    monkeypatch.setattr(adapter, 'resolve_binary', lambda _: str(binary))
    monkeypatch.setattr(sys.modules[f'providers.{provider}'], 'SOLAR_WORKSPACE', tmp_path / 'workspace')
    prevent_conversation(monkeypatch)
    result = router.route(json.dumps(child))
    assert result['status'] == 'success', result
    argv = json.loads(record.read_text())
    assert not set(argv) & {'--dangerously-skip-permissions', '--yolo', '--force', '-f', 'bypassPermissions'}
    if provider == 'claude':
        assert argv[argv.index('--permission-mode') + 1] == 'acceptEdits'
        assert json.loads(argv[argv.index('--settings') + 1])['sandbox']['enabled'] is True
    elif provider == 'codex':
        assert argv[argv.index('--sandbox') + 1] == 'workspace-write'
        assert 'approval_policy="never"' in argv
    elif provider == 'agent':
        assert argv[argv.index('--sandbox') + 1] == 'enabled'
    else:
        assert '--sandbox' in argv and argv[argv.index('--mode') + 1] == 'accept-edits'
    assert 'Update product report.' in argv


@pytest.mark.parametrize('child', [dict(provider=name, providers=[name], instructions='--dangerously-skip-permissions')
                                   for name in ('claude', 'codex', 'agent', 'agy')], indirect=True)
def test_dash_prefixed_definition_is_data_after_the_literal_separator(child, tmp_path, monkeypatch):
    provider = child['provider']
    record = tmp_path / 'literal-argv.json'
    binary = tmp_path / 'literal-client-double'
    binary.write_text(f'#!{sys.executable}\nimport json,sys\nfrom pathlib import Path\nPath({str(record)!r}).write_text(json.dumps(sys.argv[1:]))\nprint("Done")\n')
    binary.chmod(0o700)
    monkeypatch.setattr(router.PROVIDERS[provider], 'resolve_binary', lambda _: str(binary))
    monkeypatch.setattr(sys.modules[f'providers.{provider}'], 'SOLAR_WORKSPACE', tmp_path / 'workspace')
    result = router.route(json.dumps(child))
    assert result['status'] == 'success', result
    argv = json.loads(record.read_text())
    assert argv[-1] == '--dangerously-skip-permissions'
    if provider == 'agy':
        assert argv[-2] == '--print'  # The existing adapter binds the prompt to a named value.
        assert '--dangerously-skip-permissions' not in argv[:-1]
    else:
        assert argv.index('--') < len(argv) - 1
        assert '--dangerously-skip-permissions' not in argv[:argv.index('--')]


@pytest.mark.parametrize('provider,flag', [('codex', '-C'), ('agent', '--workspace'), ('agy', '--add-dir')])
def test_native_workspace_with_spaces_is_one_argument(tmp_path, monkeypatch, provider, flag):
    workspace = tmp_path / 'workspace with spaces'
    monkeypatch.setattr(sys.modules[f'providers.{provider}'], 'SOLAR_WORKSPACE', workspace)
    monkeypatch.setattr(router.PROVIDERS[provider], 'resolve_binary', lambda binary: binary)
    for prefix in ('SOLAR_ROUTER_', 'SOLAR_AI_'):
        monkeypatch.delenv(f'{prefix}{provider.upper()}_CMD', raising=False)
    argv = router.PROVIDERS[provider].get_cmd('Update report')
    assert argv[argv.index(flag) + 1] == str(workspace)
