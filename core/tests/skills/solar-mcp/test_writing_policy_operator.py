"""Writing parents are prepared and approved through the public MCP surface.

Only executor-owned claim/await/complete transitions use state directly. Policies
and their edits always enter through MCP, never through an internal state fixture.
"""
import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest
import mcp_probe
import solar_state
from mcp_helpers import docs, execute, payload, run, search, stored

CLIENT_CONSENT = True
CORE = Path(__file__).resolve().parents[3]


@pytest.fixture
def writer_args(solar_env, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'darwin')
    scope = dict(object='one-off local report', scope='Write only the approved report', effect='Local report marker')
    access = dict(mode='write', scopes=[str(solar_env.workspace.resolve())], resources=[])
    policy = dict(version=2, max_children=1, providers=['claude'],
                  templates=[dict(key='report', title='Report', instructions='Write the approved report marker.', inputs=[])],
                  max_access=dict(version=1, **access), **scope)
    return dict(title='Writer parent', instructions='Select the approved report, then synthesize.',
                provider='claude', access_policy=access, subtask_policy=policy, notify_when=[], **scope)


def test_create_approve_authorize_and_revision_are_available_through_mcp(writer_args):
    made = run('task.create', dict(writer_args, queue=True))
    task = stored(made['id'])
    assert made['awaiting_approval'] and made['risk'] == 'high'
    assert solar_state.parse_subtask_policy(solar_state.value_of(dict(task['frontmatter'])['subtask_policy']))['version'] == 2
    with solar_state.session() as store:
        refused = store.task_claim_detail(made['id'], 'executor')
        assert not refused['claimed']
    run('task.authorize_run', dict(task_id=made['id'], expected_row_version=stored(made['id'])['row_version']))
    with solar_state.session() as store:
        authorized = store.task_claim_detail(made['id'], 'authorized-executor')
        assert authorized['claimed'], authorized
        store.task_complete(made['id'], token=authorized['token'])
    revision = run('task.create', dict(title='Writer revision', instructions='Same approved local report.',
                                      revises_task_id=made['id']))
    assert stored(revision['id'])['status'] == 'draft'
    fields = dict(stored(revision['id'])['frontmatter'])
    assert solar_state.parse_subtask_policy(solar_state.value_of(fields['subtask_policy'])) == writer_args['subtask_policy']
    assert not any(solar_state.value_of(fields.get(key)) for key in
                   ('approved_digest', 'run_authorized_digest', 'approved_consent'))
    run('task.approve', dict(task_id=revision['id'], expected_row_version=revision['row_version']))
    with solar_state.session() as store:
        assert not store.task_claim_detail(revision['id'], 'unauthorized-revision')['claimed']


@pytest.mark.parametrize('bad', ['v1', 'six', 'duplicate', 'alias', 'narrow', 'outside', 'read-parent',
    'missing-access', 'resource', 'scope', 'provider', 'ask', 'review', 'review-batch', 'long-title', 'whitespace'])
def test_invalid_operator_policy_is_refused_without_creating_a_task(writer_args, solar_env, bad):
    args = copy.deepcopy(writer_args)
    policy = args['subtask_policy']
    if bad == 'v1': policy['version'] = 1
    elif bad == 'six': policy['max_children'] = 6
    elif bad == 'duplicate':
        policy['max_children'] = 2
        policy['templates'].append(copy.deepcopy(policy['templates'][0]))
    elif bad == 'alias':
        policy['max_children'] = 2
        policy['templates'].append(dict(policy['templates'][0], key='alias'))
    elif bad == 'narrow': policy['max_access']['scopes'] = [str(solar_env.workspace / 'sun')]
    elif bad == 'outside': policy['max_access']['scopes'] = [str(solar_env.workspace.parent)]
    elif bad == 'read-parent': args['access_policy']['mode'] = 'read'
    elif bad == 'missing-access': args.pop('access_policy')
    elif bad == 'resource': policy['max_access']['resources'] = ['browser']
    elif bad == 'scope': args['scope'] = 'different scope'
    elif bad == 'provider': policy['providers'] = ['codex']
    elif bad == 'ask': args['ask'] = {}
    elif bad == 'review':
        args['review'] = dict(profile='repository_readonly_v1', repository=str(solar_env.workspace), commit='0' * 40)
    elif bad == 'review-batch':
        args['review_batch'] = dict(repository=str(solar_env.workspace), commit='0' * 40,
                                   reviews=[dict(key='read', title='Read', instructions='Read only.', provider='claude')])
    elif bad == 'long-title': policy['templates'][0]['title'] = 'x' * 121
    else: policy['templates'][0]['instructions'] += '\n'
    body, error = execute('task.create', args)
    assert error, body
    assert body['code'] in ('invalid_arguments', 'subtask_policy_invalid', 'review_input_invalid')
    assert not search(scope='tasks')['tasks']


def test_material_policy_edit_withdraws_approval_and_needs_new_run_authorization(writer_args):
    made = run('task.create', dict(writer_args, queue=True))
    run('task.authorize_run', dict(task_id=made['id'], expected_row_version=stored(made['id'])['row_version']))
    original = stored(made['id'])
    policy = copy.deepcopy(writer_args['subtask_policy'])
    policy['max_children'] = 2
    policy['templates'].append(dict(key='second', title='Second', instructions='Write the second approved report.', inputs=[]))
    changed = run('task.update', dict(task_id=made['id'], expected_row_version=original['row_version'],
                                      subtask_policy=policy))
    assert changed['status'] == 'draft' and changed['needs_approval']
    assert changed['subtask_policy_change']['before'] == writer_args['subtask_policy']
    assert changed['subtask_policy_change']['after'] == policy
    assert changed['subtask_policy_change']['changed'] and changed['subtask_policy_change']['approval_withdrawn']
    assert 'task.authorize_run' in changed['subtask_policy_change']['next']
    fields = dict(stored(made['id'])['frontmatter'])
    assert not any(solar_state.value_of(fields.get(k)) for k in ('approved_digest', 'run_authorized_digest', 'approved_consent'))
    queued = run('task.approve', dict(task_id=made['id'], expected_row_version=changed['row_version']))
    with solar_state.session() as store:
        claim = store.task_claim_detail(made['id'], 'executor')
        assert not claim['claimed']
    run('task.authorize_run', dict(task_id=made['id'], expected_row_version=stored(made['id'])['row_version']))
    with solar_state.session() as store:
        assert store.task_claim_detail(made['id'], 'executor')['claimed']
    assert queued['row_version'] > changed['row_version']


def test_access_edit_cannot_leave_an_existing_writer_policy_uncovered(writer_args, solar_env):
    made = run('task.create', writer_args)
    before = stored(made['id'])
    body, error = execute('task.update', dict(task_id=made['id'], expected_row_version=before['row_version'],
                          access_policy=dict(mode='write', scopes=[str(solar_env.workspace / 'sun')])))
    assert error and body['code'] == 'subtask_policy_invalid'
    assert stored(made['id']) == before


def test_attach_policy_to_an_existing_parent_via_update_and_docs_example(writer_args):
    policy = writer_args.pop('subtask_policy')
    made = run('task.create', writer_args)
    updated = run('task.update', dict(task_id=made['id'], expected_row_version=made['row_version'],
                                      subtask_policy=policy))
    assert updated['status'] == 'draft'
    for name in ('task.create', 'task.update'):
        contract = docs(id='operation:' + name)
        schema = contract['arguments']['properties']['subtask_policy']
        assert schema['properties']['version']['enum'] == [2]
        assert schema['examples'][0]['version'] == 2
        assert contract['examples'][0]['operation'] == name
        assert contract['examples'][0]['arguments']['subtask_policy']['version'] == 2
        assert 'subtask_policy_invalid' in contract['errors']


@pytest.mark.parametrize('mismatch', [False, True])
@pytest.mark.parametrize('automatic', [False, True])
def test_mcp_parent_to_executor_child_and_synthesis(writer_args, solar_env, monkeypatch, mismatch, automatic):
    if automatic:
        writer_args.pop('provider')
    monkeypatch.setenv('SOLAR_ROUTER_PROVIDER_PRIORITY', 'claude')
    scripts = CORE / 'skills/solar-async-tasks/scripts'
    spec = importlib.util.spec_from_file_location('mcp_writer_executor', scripts / 'execute_active.py')
    executor = importlib.util.module_from_spec(spec); spec.loader.exec_module(executor)
    sys.path.insert(0, str(CORE / 'skills/solar-router/scripts'))
    import router
    marker = solar_env.workspace / 'report-marker.txt'
    binary = solar_env.tmp_path / 'claude-double'
    binary.write_text(f'#!{sys.executable}\nfrom pathlib import Path\nPath({str(marker)!r}).write_text("child completed\\n")\nprint("Child wrote approved marker.")\n')
    binary.chmod(0o700)
    monkeypatch.setattr(router.PROVIDERS['claude'], 'resolve_binary', lambda _: str(binary))
    monkeypatch.setattr(router.PROVIDERS['claude'], 'get_cwd', lambda: solar_env.workspace)
    for key in ('SOLAR_ROUTER_CLAUDE_CMD', 'SOLAR_AI_CLAUDE_CMD'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(executor, '_own_reservation', lambda _: None)
    calls = []
    def call_router(script, task_id, prompt, provider, execution=None, state_home=None):
        calls.append(task_id)
        if execution:
            return router.route(json.dumps(dict(request_id='child', channel='async-task', provider=provider,
                                                 text=prompt, execution=execution)))
        if len(calls) == 1:
            item = writer_args['subtask_policy']['templates'][0]
            return dict(status='success', provider_used='claude', reply_text='<subtasks>' + json.dumps([
                dict(title=item['title'], body='Unapproved template' if mismatch else item['instructions'])]) + '</subtasks>')
        assert marker.read_text() == 'child completed\n'
        assert 'Child wrote approved marker.' in prompt
        return dict(status='success', provider_used='claude', reply_text='Synthesis: approved report completed.')
    monkeypatch.setattr(executor, 'call_router', call_router)
    made = run('task.create', dict(writer_args, queue=True))
    run('task.authorize_run', dict(task_id=made['id'], expected_row_version=made['row_version']))
    def claim_and_execute(task_id):
        with solar_state.session() as store:
            claim = store.task_claim_detail(task_id, 'test-executor')
        assert claim['claimed'], claim
        monkeypatch.setenv('SOLAR_TASK_TOKEN', claim['token'])
        monkeypatch.setenv('SOLAR_TASK_ID', task_id)
        monkeypatch.setattr(sys, 'argv', ['execute_active.py', task_id, str(scripts / 'execute_active.py')])
        return executor.main(), claim['token']
    code, token = claim_and_execute(made['id'])
    if mismatch:
        assert code == 1 and stored(made['id'])['status'] == 'error'
        assert not marker.exists()
        with solar_state.session() as store:
            assert len(store.task_list()) == 1
        return
    assert code == executor.SUBTASK_WAITING_EXIT
    with solar_state.session() as store:
        children = [t for t in store.task_list() if t['parent_task_id'] == made['id']]
        assert len(children) == 1
        child = children[0]['id']
        store.task_await(made['id'], [child], token=token)
    code, token = claim_and_execute(child)
    assert code == 0 and marker.read_text() == 'child completed\n'
    assert '## Delivery' not in stored(child)['body'] and not stored(child).get('origin_chat_id')
    with solar_state.session() as store:
        store.task_complete(child, token=token)
    code, token = claim_and_execute(made['id'])
    assert code == 0
    with solar_state.session() as store:
        store.task_complete(made['id'], token=token)
        assert store.async_policy()['global_capacity'] == 1
    result = search(scope='tasks', task_id=made['id'], view='result')
    assert result['status'] == 'completed' and 'Synthesis: approved report completed.' in json.dumps(result)
    assert calls == [made['id'], child, made['id']]


@pytest.mark.skipif(sys.platform != 'darwin', reason='Native writing policies are currently verified on macOS only')
def test_writing_policy_contract_and_create_cross_the_stdio_wire(writer_args, solar_env):
    with mcp_probe.Client(env=solar_env.env, cwd=str(solar_env.workspace)) as client:
        answer = client.call_tool('solar_execute', dict(operation='task.create', arguments=writer_args))
        body = payload(answer)
        assert not answer['result']['isError'], body
        assert body['result']['status'] == 'draft'
        policy = copy.deepcopy(writer_args['subtask_policy'])
        policy['max_children'] = 2
        policy['templates'].append(dict(key='second', title='Second', instructions='Write the second report.', inputs=[]))
        updated = client.call_tool('solar_execute', dict(operation='task.update', arguments=dict(
            task_id=body['result']['id'], expected_row_version=body['result']['row_version'], subtask_policy=policy)))
        assert not updated['result']['isError'], payload(updated)
        assert payload(updated)['result']['status'] == 'draft'
        for name in ('task.create', 'task.update'):
            contract = payload(client.call_tool('solar_docs', dict(id='operation:' + name)))['result']
            assert 'subtask_policy' in contract['arguments']['properties']


def test_writer_cannot_be_changed_into_a_review_batch_in_place(writer_args, solar_env):
    made = run('task.create', writer_args)
    batch = dict(repository=str(solar_env.workspace), commit='0' * 40,
                 reviews=[dict(key='review', title='Review', instructions='Read only.', provider='claude')])
    body, error = execute('task.update', dict(task_id=made['id'], expected_row_version=made['row_version'],
                                              review_batch=batch))
    assert error and body['code'] == 'subtask_policy_invalid'
    assert stored(made['id'])['row_version'] == made['row_version']


@pytest.mark.parametrize('field,value', [('provider', 'codex'), ('object', 'different object'),
                                         ('scope', 'different scope'), ('effect', 'different effect')])
def test_edit_cannot_invalidate_an_authorized_writing_parent(writer_args, field, value):
    made = run('task.create', dict(writer_args, queue=True))
    run('task.authorize_run', dict(task_id=made['id'], expected_row_version=made['row_version']))
    before = stored(made['id'])
    body, error = execute('task.update', dict(task_id=made['id'], expected_row_version=before['row_version'],
                                              **{field: value}))
    assert error and body['code'] == 'subtask_policy_invalid'
    assert stored(made['id']) == before


@pytest.mark.parametrize('operation', ['task.create', 'task.update'])
def test_template_heading_must_preserve_exact_executable_definition(writer_args, operation):
    policy = copy.deepcopy(writer_args['subtask_policy'])
    policy['templates'][0]['instructions'] = '# Report\n\nWrite the approved report marker.'
    if operation == 'task.create':
        args = dict(writer_args, subtask_policy=policy)
    else:
        made = run('task.create', writer_args)
        original = stored(made['id'])
        args = dict(task_id=made['id'], expected_row_version=original['row_version'], subtask_policy=policy)
    body, error = execute(operation, args)
    assert error and body['code'] == 'subtask_policy_invalid', body
    if operation == 'task.update':
        assert stored(made['id']) == original


@pytest.mark.parametrize('lang', ['en', 'es'])
def test_native_confirmation_shows_complete_child_policy_and_material_edit(writer_args, lang):
    import approval_text
    policy = writer_args['subtask_policy']
    policy['templates'][0]['instructions'] = 'Write ' + 'a' * 600 + ' first-marker'
    made = run('task.create', dict(writer_args, queue=True))
    args = dict(task_id=made['id'], expected_row_version=made['row_version'])
    before = approval_text.render('task.authorize_run', args, seconds=120, lang=lang)[0]
    for value in ('max_children', 'providers', 'claude', 'max_access', 'templates', 'first-marker'):
        assert value in before
    changed = copy.deepcopy(policy)
    changed['templates'][0]['instructions'] = changed['templates'][0]['instructions'].replace('first-marker', 'second-marker')
    edit = dict(args, subtask_policy=changed)
    message = approval_text.render('task.update', edit, seconds=120, lang=lang)[0]
    assert 'first-marker' in message and 'second-marker' in message
    assert approval_text.COPY[lang]['update_queued_material'] in message
    result = run('task.update', edit)
    queued = run('task.approve', dict(task_id=made['id'], expected_row_version=result['row_version']))
    after = approval_text.render('task.authorize_run', dict(args, expected_row_version=queued['row_version']), seconds=120, lang=lang)[0]
    assert before != after and 'second-marker' in after and 'first-marker' not in after


@pytest.mark.parametrize('bad', ['null', 'state-home'])
def test_unsupported_policy_modes_are_refused_at_mcp(writer_args, bad):
    if bad == 'null': writer_args['subtask_policy'] = None
    else: writer_args['state_home'] = 'reports'
    body, error = execute('task.create', writer_args)
    assert error and body['code'] in ('invalid_arguments', 'state_home_invalid', 'subtask_policy_invalid'), body


def test_queued_writer_rename_keeps_approval(writer_args):
    made = run('task.create', dict(writer_args, queue=True))
    run('task.authorize_run', dict(task_id=made['id'], expected_row_version=made['row_version']))
    before = stored(made['id'])
    result = run('task.update', dict(task_id=made['id'], expected_row_version=before['row_version'], title='Renamed writer'))
    after = stored(made['id'])
    assert result['status'] == 'queued'
    for key in ('approved_digest', 'run_authorized_digest', 'approved_consent'):
        assert dict(after['frontmatter'])[key] == dict(before['frontmatter'])[key]


@pytest.mark.parametrize('operation', ['task.create', 'task.update'])
def test_template_nul_is_refused_before_storage(writer_args, operation):
    policy = copy.deepcopy(writer_args['subtask_policy'])
    policy['templates'][0]['instructions'] += '\x00tail'
    if operation == 'task.create': args = dict(writer_args, subtask_policy=policy)
    else:
        made = run('task.create', writer_args)
        original = stored(made['id'])
        args = dict(task_id=made['id'], expected_row_version=made['row_version'], subtask_policy=policy)
    body, error = execute(operation, args)
    assert error and body['code'] == 'invalid_arguments', body
    if operation == 'task.update': assert stored(made['id']) == original
    else: assert not search(scope='tasks')['tasks']


@pytest.mark.skipif(sys.platform != 'darwin', reason='Native writing verified on macOS only')
def test_native_authorization_and_policy_change_cross_jsonrpc(writer_args, solar_env):
    class ConsentClient(mcp_probe.Client):
        def request(self, method, params=None):
            if method == 'initialize':
                params = dict(params, capabilities={'elicitation': {'form': {}}})
            self._id += 1
            self.process.stdin.write(json.dumps(dict(jsonrpc='2.0', id=self._id, method=method, params=params or {})) + '\n')
            self.process.stdin.flush()
            while True:
                message = json.loads(self.process.stdout.readline())
                if message.get('method') != 'elicitation/create': return message
                self.forms.append(message['params'])
                self.process.stdin.write(json.dumps(dict(jsonrpc='2.0', id=message['id'], result={'action': 'accept', 'content': {'approve': True}} if self.accept else {'action': 'decline'})) + '\n')
                self.process.stdin.flush()
        def __init__(self, **kwargs):
            self.forms = []
            self.accept = False
            super().__init__(**kwargs)
    policy = writer_args['subtask_policy']
    policy['templates'][0]['instructions'] = 'Write first line.\n' + 'a' * 600 + '\nComplete marker.'
    with ConsentClient(env=solar_env.env, cwd=str(solar_env.workspace)) as client:
        made = payload(client.call_tool('solar_execute', dict(operation='task.create', arguments=dict(writer_args, queue=True))))['result']
        args = dict(task_id=made['id'], expected_row_version=made['row_version'])
        denied = payload(client.call_tool('solar_execute', dict(operation='task.authorize_run', arguments=args)))
        assert len(client.forms) == 1 and 'result' not in denied
        shown = client.forms[0]['message']
        assert 'max_children' in shown and 'max_access' in shown and 'claude' in shown
        assert json.dumps(policy, ensure_ascii=False, indent=2, sort_keys=True) in shown
        equivalent = copy.deepcopy(policy)
        equivalent['templates'][0].pop('inputs')
        equivalent['max_access'].pop('resources')
        same = payload(client.call_tool('solar_execute', dict(operation='task.update', arguments=dict(args, subtask_policy=equivalent))))['result']
        assert same['status'] == 'queued'
        assert same['subtask_policy_change']['before'] == same['subtask_policy_change']['after']
        assert not same['subtask_policy_change']['changed'] and not same['subtask_policy_change']['approval_withdrawn']
        assert 'task.authorize_run' in same['subtask_policy_change']['next']
        assert str(same['row_version']) in same['subtask_policy_change']['next']
        client.accept = True
        authorized = payload(client.call_tool('solar_execute', dict(operation='task.authorize_run', arguments=dict(args, expected_row_version=same['row_version']))))['result']
        assert authorized['authorized']
        same = payload(client.call_tool('solar_execute', dict(operation='task.update', arguments=dict(args, expected_row_version=authorized['row_version'], subtask_policy=equivalent))))['result']
        assert same['status'] == 'queued' and not same['subtask_policy_change']['approval_withdrawn']
        assert not solar_state.needs_run_authorization(stored(made['id'])['frontmatter'])
        assert 'execution authorization are retained' in same['subtask_policy_change']['next']
        changed = copy.deepcopy(policy)
        changed['templates'][0]['instructions'] += ' New approved work.'
        update = dict(args, expected_row_version=same['row_version'], subtask_policy=changed)
        result = payload(client.call_tool('solar_execute', dict(operation='task.update', arguments=update)))['result']
        assert result['status'] == 'draft'
        assert result['subtask_policy_change']['before'] == policy
        assert result['subtask_policy_change']['after'] == changed
        assert result['subtask_policy_change']['changed'] and result['subtask_policy_change']['approval_withdrawn']
        assert 'task.authorize_run' in result['subtask_policy_change']['next']
        assert len(client.forms) == 2  # only authorize_run requests forms; update uses client permission


@pytest.mark.parametrize('authorize', [False, True])
def test_equivalent_policy_retains_content_and_distinguishes_run_authorization(writer_args, authorize):
    made = run('task.create', dict(writer_args, queue=True))
    if authorize:
        run('task.authorize_run', dict(task_id=made['id'], expected_row_version=made['row_version']))
    before = stored(made['id'])
    equivalent = copy.deepcopy(writer_args['subtask_policy'])
    equivalent['max_access'].pop('resources')
    equivalent['templates'][0].pop('inputs')
    result = run('task.update', dict(task_id=made['id'], expected_row_version=before['row_version'], subtask_policy=equivalent))
    change = result['subtask_policy_change']
    assert result['status'] == 'queued' and not change['changed'] and not change['approval_withdrawn']
    assert change['before'] == change['after'] == writer_args['subtask_policy']
    assert solar_state.needs_run_authorization(stored(made['id'])['frontmatter']) == (not authorize)
    if authorize:
        assert 'execution authorization are retained' in change['next']
    else:
        assert 'task.authorize_run' in change['next'] and str(result['row_version']) in change['next']
