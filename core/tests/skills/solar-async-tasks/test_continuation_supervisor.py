"""The supervisor never leaves an admitted continuation task holding capacity after its binding broke."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from supervisor_support import CORE_ROOT  # noqa: F401 - puts the skill scripts on sys.path


class Store:
    """Just the store surface the supervisor touches on this path."""

    def __init__(self, reason, fail_code="continuation_policy_removed"):
        self.reason, self.fail_code, self.failed = reason, fail_code, []

    def task_adopt(self, task_id, worker):
        return dict(adopted=False, reason=self.reason)

    def continuation_fail_broken(self, task_id):
        self.failed.append(task_id)
        return self.fail_code, "run-7"


@pytest.fixture
def sup(rig, monkeypatch):
    def build(store):
        supervisor = rig.build()

        @contextmanager
        def session():
            yield store

        notices = []
        monkeypatch.setattr(supervisor, "_session", session)
        monkeypatch.setattr(supervisor, "_notify_failure", lambda task_id, run="": notices.append((task_id, run)))
        return SimpleNamespace(supervisor=supervisor, notices=notices)
    return build


@pytest.mark.parametrize("entry", ["_adopt_token", "_take_over"])
def test_a_refused_adoption_for_a_broken_binding_fails_the_task(sup, entry):
    store = Store("continuation_policy_removed")
    built = sup(store)
    result = getattr(built.supervisor, entry)("t-1")
    assert result is None
    assert store.failed == ["t-1"] and built.notices == [("t-1", "run-7")]


@pytest.mark.parametrize("reason", ["lease_valid", "owner_alive", "maintenance", "not_active"])
def test_other_adoption_refusals_leave_the_task_alone(sup, reason):
    store = Store(reason)
    built = sup(store)
    assert built.supervisor._adopt_token("t-1") is None
    assert store.failed == [] and built.notices == []
