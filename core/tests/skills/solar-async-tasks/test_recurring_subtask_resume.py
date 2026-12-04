"""Supervisor, start_next and the executor honour an open recurring subtask batch."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

_CORE = Path(__file__).resolve().parents[3]
SCRIPTS = _CORE / "skills" / "solar-async-tasks" / "scripts"
STATE = _CORE / "skills" / "solar-state" / "scripts"
for _path in (SCRIPTS, STATE, _CORE / "tests" / "support"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import execute_active  # noqa: E402
import solar_state  # noqa: E402
import supervisor as supervisor_mod  # noqa: E402
import supervisor_lib as lib  # noqa: E402
from dead_process import dead_pid  # noqa: E402
from queue_mirror import env_for, prepare  # noqa: E402

MONDAY = datetime(2026, 12, 7, 8, 45, tzinfo=timezone.utc)
MONDAY_NOON = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def _runtime(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return prepare(tmp_path / "sun" / "runtime" / "async-tasks", workspace)


def _writing_parent(store, workspace: Path) -> tuple[str, dict]:
    access = dict(version=1, mode="write", scopes=[str(workspace)], resources=[])
    scope = dict(object="weekly report", scope="Update approved workspace reports",
                 effect="Local report files")
    policy = dict(version=2, max_children=1, providers=["claude"],
                  templates=[dict(key="area-0", title="Area 0", instructions="Update report 0.", inputs=[])],
                  max_access=access, **scope)
    fields = [("title", json.dumps("Parent")), ("provider", json.dumps("claude")),
              ("recurring", json.dumps("true")), ("scheduled_time", json.dumps("08:45")),
              ("scheduled_weekdays", json.dumps("1,2,3,4,5")), ("scheduled_timezone", json.dumps("UTC")),
              ("access_policy", json.dumps(access)), ("subtask_policy", json.dumps(policy)),
              *[(key, json.dumps(value)) for key, value in scope.items()]]
    parent = store.task_create(fields, "Select the report, then synthesize.\n", status="draft")
    store.task_approve(parent)
    return parent, policy


def _release_ended(store, task_id: str, token: str, pid: int) -> None:
    store.conn.execute("INSERT OR IGNORE INTO execution_groups (token, pgid) VALUES (?, ?)", (token, pid))
    released = store.reservation_finish(task_id, token, groups=lambda _pgid: [])
    assert released["released"], released


def _child(store, title: str, *, status: str, body: str) -> str:
    child = store.task_create([("title", json.dumps(title))], f"\n# {title}\n\nWork.\n", status="queued")
    claim = store.task_claim_detail(child, "child")
    assert claim["claimed"], claim
    if status == "error":
        store.task_fail(child, body, token=claim["token"])
    elif status == "cancelled":
        store.task_complete(child, cancelled=True, token=claim["token"])
    else:
        store.task_complete(child, token=claim["token"])
    return child


def test_subtask_results_keep_failed_and_cancelled_terminals(tmp_path):
    _runtime(tmp_path)
    with solar_state.session() as store:
        failed = _child(store, "Failed", status="error",
                        body="## Execution Error\n- error_code: child_failed\n- error: disk full\n")
        cancelled = _child(store, "Cancelled", status="cancelled", body="")
        parent = store.task_create(
            [("title", json.dumps("Parent")),
             ("subtask_ids", json.dumps(f"area-fail={failed},area-cancel={cancelled}"))],
            "Select the report, then synthesize.\n", status="queued")
    execute_active.record_subtask_results(parent, Path("."))
    with solar_state.session() as store:
        body = store.task_get(parent)["body"]
    assert "### area-fail — error" in body and "disk full" in body
    assert "### area-cancel — cancelled" in body


def test_pre_phase_waits_when_materialized_children_are_still_running(tmp_path):
    _runtime(tmp_path)
    with solar_state.session() as store:
        child = store.task_create([("title", json.dumps("Child"))], "\n# Child\n\nWork.\n", status="queued")
        parent = store.task_create(
            [("title", json.dumps("Parent")), ("subtask_ids", json.dumps(f"area-0={child}"))],
            "Select the report, then synthesize.\n", status="queued")
    assert execute_active.subtask_pre_phase(parent, Path("."), parent, "Parent", Path("log")) == "waiting"
    with solar_state.session() as store:
        claim = store.task_claim_detail(child, "child")
        store.task_complete(child, token=claim["token"])
    assert execute_active.subtask_pre_phase(parent, Path("."), parent, "Parent", Path("log")) == "ready"
    with solar_state.session() as store:
        assert "### area-0 — completed" in store.task_get(parent)["body"]


def test_start_next_does_not_restamp_a_continuation(tmp_path):
    env = env_for(tmp_path / "sun" / "runtime" / "async-tasks",
                  {**os.environ, "SOLAR_WORKSPACE": str(tmp_path / "workspace")})
    (tmp_path / "workspace").mkdir(exist_ok=True)
    with solar_state.session() as store:
        child = _child(store, "Child", status="completed", body="")
        parent = store.task_create(
            [("title", json.dumps("Parent")), ("recurring", json.dumps("true")),
             ("scheduled_time", json.dumps("08:45")), ("scheduled_weekdays", json.dumps("1")),
             ("scheduled_timezone", json.dumps("UTC")),
             ("recurring_last_run", json.dumps("2999-01-01T00:00:00Z"))],
            "\n# Parent\n\nRun.\n", status="queued")
        untouched = store.task_field(parent, "recurring_last_run")
    refused = subprocess.run(["bash", str(SCRIPTS / "start_next.sh")], env=env,
                             text=True, capture_output=True, timeout=60)
    assert refused.returncode == 0 and "No tasks ready" in refused.stdout, refused.stderr
    with solar_state.session() as store:
        store.task_set(parent, "subtask_ids", json.dumps(f"area-0={child}"))
        store.task_set(parent, "blocked_by_task_ids", json.dumps(child))
    started = subprocess.run(["bash", str(SCRIPTS / "start_next.sh")], env=env,
                             text=True, capture_output=True, timeout=60)
    assert started.returncode == 0 and parent in started.stdout, started.stderr
    with solar_state.session() as store:
        assert store.task_status(parent) == "active"
        assert store.task_field(parent, "recurring_last_run") == untouched
        assert store.task_field(parent, "blocked_by_task_ids") is None


def test_supervisor_restart_parks_the_open_batch_until_the_child_finishes(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")
    supervisor = supervisor_mod.Supervisor(lib.Context(runtime), install_signals=False)
    gone = dead_pid()
    with solar_state.session() as store:
        parent, _policy = _writing_parent(store, tmp_path / "workspace")
        claimed = store.task_claim_next_detail("worker", now=MONDAY)
        assert claimed["task"]["id"] == parent
        token = claimed["token"]
        store.task_set(parent, "recurring_last_run", json.dumps("2026-12-07T08:45:00Z"))
        children = store.materialize_children(
            parent, [dict(title="Area 0", body="Update report 0.", provider="claude")], token=token)
        store.reservation_attach(parent, token, pid=gone)
        last_run = store.task_field(parent, "recurring_last_run")
    execution = supervisor_mod.Execution(parent, token, "worker", pid=gone)
    assert supervisor._finalize(execution, 1) == "parked_for_subtasks"
    with solar_state.session() as store:
        assert store.task_status(parent) == "queued"
        assert children[0]["id"] in (store.task_field(parent, "blocked_by_task_ids") or "")
        assert store.task_field(parent, "recurring_last_run") == last_run
        _release_ended(store, parent, token, gone)
        claim = store.task_claim_detail(children[0]["id"], "child")
        store.task_complete(children[0]["id"], token=claim["token"])
        resumed = store.task_claim_next_detail("resume", now=MONDAY_NOON)
        assert resumed["task"]["id"] == parent, resumed
        assert store.stamp_recurring_occurrence(parent) is False
        assert store.task_field(parent, "recurring_last_run") == last_run


def test_supervisor_does_not_replay_a_synthesis_that_already_started(tmp_path, monkeypatch):
    runtime = _runtime(tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")
    supervisor = supervisor_mod.Supervisor(lib.Context(runtime), install_signals=False)
    gone = dead_pid()
    with solar_state.session() as store:
        parent, _policy = _writing_parent(store, tmp_path / "workspace")
        claimed = store.task_claim_next_detail("worker", now=MONDAY)
        token = claimed["token"]
        children = store.materialize_children(
            parent, [dict(title="Area 0", body="Update report 0.", provider="claude")], token=token)
        store.task_await(parent, [children[0]["id"]], token=token)
        child = store.task_claim_detail(children[0]["id"], "child")
        store.task_complete(children[0]["id"], token=child["token"])
        resumed = store.task_claim_next_detail("resume", now=MONDAY_NOON)
        assert resumed["task"]["id"] == parent, resumed
        assert store.synthesis_begin(parent, token=resumed["token"]) is True
        store.reservation_attach(parent, resumed["token"], pid=gone)
    started = supervisor_mod.Execution(parent, resumed["token"], "resume", pid=gone)
    assert supervisor._finalize(started, 1) == "failed_uncertain"
    with solar_state.session() as store:
        assert store.task_status(parent) == "error"
        assert "uncertain" in store.task_get(parent)["body"]
        assert store.task_claim_next_detail("worker", now=MONDAY_NOON)["task"] is None


def test_executor_fails_closed_when_synthesis_already_started(tmp_path, monkeypatch):
    _runtime(tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")
    with solar_state.session() as store:
        parent, _policy = _writing_parent(store, tmp_path / "workspace")
        claimed = store.task_claim_next_detail("worker", now=MONDAY)
        token = claimed["token"]
        children = store.materialize_children(
            parent, [dict(title="Area 0", body="Update report 0.", provider="claude")], token=token)
        store.task_await(parent, [children[0]["id"]], token=token)
        child = store.task_claim_detail(children[0]["id"], "child")
        store.task_complete(children[0]["id"], token=child["token"])
        resumed = store.task_claim_next_detail("resume", now=MONDAY_NOON)
        assert store.synthesis_begin(parent, token=resumed["token"]) is True
    called = tmp_path / "router-called"
    router = tmp_path / "router.py"
    router.write_text("from pathlib import Path\nimport sys\n"
                      f"Path({str(called)!r}).write_text('called')\n"
                      "sys.exit('router must not run')\n")
    monkeypatch.setenv("SOLAR_TASK_TOKEN", resumed["token"])
    # main() writes SOLAR_TASK_ID into the process environment. Track it so the suite
    # does not inherit an executing-provider identity.
    monkeypatch.setenv("SOLAR_TASK_ID", parent)
    monkeypatch.setattr(sys, "argv", ["execute_active.py", parent, str(router)])

    class _NoHeartbeat:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            return None

    # A stale reservation makes the real heartbeat thread os._exit and kill pytest.
    monkeypatch.setattr(execute_active.threading, "Thread", _NoHeartbeat)
    assert execute_active.main() == 1
    assert not called.exists()
    with solar_state.session() as store:
        assert store.task_status(parent) == "error"
        assert store.task_field(parent, "failure_code") == "subtask_synthesis_uncertain"
