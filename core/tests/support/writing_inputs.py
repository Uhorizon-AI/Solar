"""An exact, explicitly authorized writing batch for isolated worker/router tests."""
import json
from pathlib import Path


def create_writing_parent(store, workspace):
    zone = str(Path(workspace).resolve())
    access = dict(version=1, mode='write', scopes=[zone], resources=[])
    scope = dict(object='report', scope='Update local report', effect='Local files')
    policy = dict(version=2, max_children=1, providers=['claude'], max_access=access,
                  templates=[dict(key='product', title='Product', instructions='Update product report.', inputs=[])],
                  **scope)
    fields = dict(title='Parent', provider='claude', access_policy=json.dumps(access),
                  subtask_policy=json.dumps(policy), **scope)
    parent = store.task_create([(k, json.dumps(v)) for k, v in fields.items()], 'Select reports.', status='queued')
    claim = store.task_claim_detail(parent, 'parent')
    assert claim['claimed'], claim
    declarations = [dict(title='Product', body='Update product report.', provider='claude')]
    return parent, claim['token'], declarations
