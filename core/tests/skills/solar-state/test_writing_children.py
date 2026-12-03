"""Writing children inherit exact, bounded parent authority, never new grants."""
import json
import sys

import pytest
import solar_state


@pytest.fixture
def writer(ready, tmp_path, monkeypatch):
    workspace = tmp_path / 'workspace'
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv('SOLAR_WORKSPACE', str(workspace))
    monkeypatch.setattr(sys, 'platform', 'darwin')
    access = dict(version=1, mode='write', scopes=[str(workspace)], resources=[])
    scope = dict(object='weekly report', scope='Update approved workspace reports', effect='Local report files')
    templates = [dict(key=f'area-{i}', title=f'Area {i}', instructions=f'Update report {i}.', inputs=[])
                 for i in range(3)]
    policy = dict(version=2, max_children=3, providers=['claude'], templates=templates,
                  max_access=access, **scope)
    fields = dict(title='Parent', provider='claude', access_policy=json.dumps(access),
                  subtask_policy=json.dumps(policy), **scope)
    with solar_state.session(ready, auto_backup=False) as store:
        yield store, fields, policy, workspace


def start(writer, *, consent=False):
    store, fields, policy, _ = writer
    parent = store.task_create([(k, json.dumps(v)) for k, v in fields.items()],
                               'Select the necessary approved reports, then synthesize.', status='queued')
    if consent:
        store.task_set(parent, 'approved_consent', '"client"')
        refused = store.task_claim_detail(parent, 'parent')
        assert not refused['claimed']
        store.task_authorize_run(parent, expected_row_version=store.task_get(parent)['row_version'])
    claimed = store.task_claim_detail(parent, 'parent')
    assert claimed['claimed'], claimed
    declarations = [dict(title=t['title'], body=t['instructions'], provider='claude')
                    for t in policy['templates'][:2]]
    return parent, claimed['token'], declarations


def test_writer_batch_selects_subset_is_atomic_idempotent_and_inherits_run_consent(writer):
    store, _, _, _ = writer
    parent, token, declarations = start(writer, consent=True)
    children = store.materialize_children(parent, declarations, token=token)
    assert store.materialize_children(parent, declarations, token=token) == children
    assert len(store.task_list()) == 3
    assert len(store.conn.execute('SELECT * FROM task_authorizations').fetchall()) == 2
    store.task_await(parent, [c['id'] for c in children], token=token)
    for child in children:
        task = store.task_get(child['id'])
        assert not solar_state.needs_run_authorization(task['frontmatter'])
        assert store.task_field(child['id'], 'subtask_policy') is None
        claim = store.task_claim_detail(child['id'], 'writer')
        assert claim['claimed'], claim
        assert store.writing_child_snapshot(child['id'], claim['token'])['fields']['provider'] == 'claude'
        store.task_complete(child['id'], token=claim['token'])
    claim = store.task_claim_detail(parent, 'synthesizer')
    assert claim['claimed'], claim
    assert store.synthesis_begin(parent, token=claim['token'])
    assert not store.synthesis_begin(parent, token=claim['token'])
    assert store.async_policy()['global_capacity'] == 1
    assert store.async_policy()['enabled_reader_profiles'] == []


@pytest.mark.parametrize('bad', ['outside', 'narrow', 'read-parent', 'missing-parent-access',
    'resource', 'provider', 'state-home', 'profile', 'executor', 'linux'])
def test_unsupported_writer_routes_never_materialize(writer, monkeypatch, bad):
    store, fields, policy, workspace = writer
    if bad == 'outside':
        policy['max_access']['scopes'] = [str(workspace.parent)]
    elif bad == 'narrow':
        policy['max_access']['scopes'] = [str(workspace / 'planet')]
    elif bad == 'read-parent':
        fields['access_policy'] = json.dumps(dict(version=1, mode='read', scopes=[str(workspace)], resources=[]))
    elif bad == 'missing-parent-access':
        fields.pop('access_policy')
    elif bad == 'resource':
        policy['max_access']['resources'] = ['browser']
    elif bad == 'provider':
        policy['providers'] = ['codex']
    elif bad == 'state-home':
        fields['state_home'] = 'expenses'
    elif bad == 'profile':
        fields['execution_profile'] = 'ask_readonly_v1'
    elif bad == 'executor':
        fields['executor'] = 'local'
    elif bad == 'linux':
        monkeypatch.setattr(sys, 'platform', 'linux')
    fields['subtask_policy'] = json.dumps(policy)
    parent, token, declarations = start(writer)
    with pytest.raises(solar_state.StateError, match='subtask_authorization_required'):
        store.materialize_children(parent, declarations, token=token)
    assert len(store.task_list()) == 1
    assert not store.conn.execute('SELECT * FROM task_links').fetchall()


@pytest.mark.parametrize('bad', ['body', 'provider', 'duplicate', 'extra', 'too-many'])
def test_invalid_declaration_rolls_back_whole_batch(writer, bad):
    store, _, _, _ = writer
    parent, token, declarations = start(writer)
    if bad == 'body':
        declarations[-1]['body'] = 'Unapproved write'
    elif bad == 'provider':
        declarations[-1]['provider'] = 'codex'
    elif bad == 'duplicate':
        declarations.append(declarations[0])
    elif bad == 'extra':
        declarations[-1]['state_home'] = 'expenses'
    else:
        declarations *= 3
    with pytest.raises(solar_state.StateError, match='subtask_authorization_required'):
        store.materialize_children(parent, declarations, token=token)
    assert len(store.task_list()) == 1


def test_retry_cannot_replace_the_batch(writer):
    store, _, _, _ = writer
    parent, token, declarations = start(writer)
    store.materialize_children(parent, declarations, token=token)
    with pytest.raises(solar_state.StateError):
        store.materialize_children(parent, declarations[:1], token=token)
    assert len(store.task_list()) == 3


@pytest.mark.parametrize('change', ['cancel', 'edit', 'child-edit', 'revoke-run', 'workspace'])
def test_authority_is_rechecked_before_claim_and_launch(writer, monkeypatch, change):
    store, _, _, workspace = writer
    parent, token, declarations = start(writer, consent=True)
    child = store.materialize_children(parent, declarations, token=token)[0]['id']
    store.task_await(parent, [child], token=token)
    claimed = store.task_claim_detail(child, 'child')
    assert claimed['claimed']
    if change == 'cancel':
        store.cancellation_request(parent)
    elif change == 'edit':
        store.task_set_body(parent, 'Different intent')
    elif change == 'child-edit':
        store.task_set_body(child, 'Unapproved effect')
    elif change == 'revoke-run':
        store.task_set(parent, 'run_authorized_digest', '"revoked"')
    else:
        other = workspace.parent / 'other'
        other.mkdir()
        monkeypatch.setenv('SOLAR_WORKSPACE', str(other))
    with pytest.raises(solar_state.StateError):
        store.writing_child_snapshot(child, claimed['token'])
    assert store.cancellation_requested(child)


def test_read_only_v1_stays_unchanged_and_v2_rejects_review_inputs(writer):
    _, _, policy, _ = writer
    policy['templates'][0]['inputs'] = ['0' * 64]
    with pytest.raises(solar_state.FormatError):
        solar_state.parse_subtask_policy(policy)


@pytest.mark.parametrize('provider', ['claude', 'codex', 'agent', 'agy', ' Claude '])
@pytest.mark.parametrize('declaration', ['omitted', 'null', 'empty', 'same'])
def test_children_inherit_the_explicit_parent_provider(writer, provider, declaration):
    store, fields, policy, _ = writer
    fields['provider'] = provider
    policy['providers'] = [provider.strip().lower()]
    fields['subtask_policy'] = json.dumps(policy)
    parent, token, declarations = start(writer)
    for item in declarations:
        item.pop('provider')
        if declaration != 'omitted':
            item['provider'] = {'null': None, 'empty': '', 'same': provider}[declaration]
    children = store.materialize_children(parent, declarations, token=token)
    for child in children:
        assert store.task_field(child['id'], 'provider') == provider.strip().lower()
    store.task_await(parent, [c['id'] for c in children], token=token)
    claim = store.task_claim_detail(children[0]['id'], 'inherited-writer')
    assert claim['claimed'], claim
    assert store.writing_child_snapshot(children[0]['id'], claim['token'])['writing_providers'] == policy['providers']


@pytest.mark.parametrize('declaration', ['omitted', 'null', 'empty'])
def test_automatic_parent_remains_automatic_in_children(writer, declaration):
    store, fields, policy, _ = writer
    fields.pop('provider')
    policy['providers'] = ['agent', 'claude', 'codex']
    fields['subtask_policy'] = json.dumps(policy)
    parent, token, declarations = start(writer)
    for item in declarations:
        item.pop('provider')
        if declaration != 'omitted':
            item['provider'] = None if declaration == 'null' else ''
    children = store.materialize_children(parent, declarations, token=token)
    assert all(store.task_field(c['id'], 'provider') is None for c in children)
    store.task_await(parent, [c['id'] for c in children], token=token)
    claim = store.task_claim_detail(children[0]['id'], 'automatic-writer')
    assert claim['claimed'], claim
    snapshot = store.writing_child_snapshot(children[0]['id'], claim['token'])
    assert snapshot['fields']['provider'] is None
    assert snapshot['writing_providers'] == policy['providers']


def test_child_cannot_pin_an_automatic_parent_to_a_different_selection_mode(writer):
    store, fields, policy, _ = writer
    fields.pop('provider')
    parent, token, declarations = start(writer)
    with pytest.raises(solar_state.StateError, match='subtask_authorization_required'):
        store.materialize_children(parent, declarations, token=token)
    assert len(store.task_list()) == 1


def test_v2_provider_ceiling_is_case_normalized_before_materialization(writer):
    store, fields, policy, _ = writer
    fields['provider'] = ' Claude '
    policy['providers'] = ['Claude', 'CLAUDE']
    fields['subtask_policy'] = json.dumps(policy)
    parent, token, declarations = start(writer)
    child = store.materialize_children(parent, declarations, token=token)[0]['id']
    store.task_await(parent, [child], token=token)
    claim = store.task_claim_detail(child, 'normalized-writer')
    assert claim['claimed'], claim
    assert store.task_field(child, 'provider') == 'claude'
    assert store.writing_child_snapshot(child, claim['token'])['writing_providers'] == ['claude']
