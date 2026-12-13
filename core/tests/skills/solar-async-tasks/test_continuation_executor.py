"""Issue #209: the executor validates durable continuation membership before anything runs.

A bound active task whose invariant no longer holds fails with its own stable reason. It is not
reprepared (no review-input recovery) and its approval fields are not rewritten; no provider starts.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

CORE_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = CORE_ROOT / "skills" / "solar-async-tasks" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(CORE_ROOT / "skills" / "solar-state" / "scripts"))

import solar_state  # noqa: E402
from queue_mirror import env_for  # noqa: E402

PROPOSAL = "a" * 64


def _admitted(tmp_path):
    (tmp_path / "planets" / "solar").mkdir(parents=True)
    task_root = tmp_path / "sun" / "runtime" / "async-tasks"
    task_root.mkdir(parents=True)
    env = env_for(task_root, {**os.environ, "SOLAR_WORKSPACE": str(tmp_path)})
    with solar_state.session() as store:
        made = store.continuation_prepare(
            planet="solar", work_ref="work-1", step_id="step-1", title="Report", instructions="Do it.",
            fields=dict(object='"o"', scope='"s"', effect='"e"', planet='"solar"', priority="normal"),
            proposal_ref="proposal-1", proposal_digest=PROPOSAL)
        task_id = made["task_id"]
        seen = store.continuation_view(task_id)
        store.continuation_resolve(dict(
            task_id=task_id, outcome="approve", request_key="k", proposal_digest=seen["proposal_digest"],
            task_fingerprint=seen["task_fingerprint"], expected_revision=seen["revision"]))
        store.task_approve(task_id)
        claimed = store.task_claim_detail(task_id, "worker")
        assert claimed["claimed"]
        return task_id, claimed["token"], env


def _run(env, task_id, token):
    # The actual executor entry point with a synthetic Router: a regressed guard cannot call a model.
    marker = Path(env["SOLAR_RUNTIME_ROOT"]) / "unexpected-provider-start"
    stub = marker.with_suffix(".py")
    stub.write_text("from pathlib import Path\nPath(" + repr(str(marker)) + ").write_text('started')\n")
    run = subprocess.run([sys.executable, str(SCRIPTS / "execute_active.py"), task_id, str(stub)],
                         env=dict(env, SOLAR_TASK_TOKEN=token, SOLAR_TASK_ID=task_id),
                         capture_output=True, text=True, timeout=30)
    assert not marker.exists(), "invalid continuation reached the synthetic Router"
    return run


def _drop_policy(store, task_id):
    with solar_state._transaction(store.conn) as conn:
        task = store.task_get(task_id)
        pairs = task["frontmatter"]
        solar_state._drop_pair(pairs, "continuation_policy")
        solar_state._write_task(conn, task_id, task["status"], pairs, task["body"], insert=False)


def _approval(store, task_id):
    return {key: store.task_field(task_id, key) for key in solar_state.APPROVAL_KEYS}


@pytest.mark.parametrize("strip_legacy_fields", [False, True])
def test_a_broken_membership_fails_with_its_own_reason_and_changes_no_approval(tmp_path, strip_legacy_fields):
    task_id, token, env = _admitted(tmp_path)
    with solar_state.session() as store:
        _drop_policy(store, task_id)
        if strip_legacy_fields:
            # An imported or legacy-shaped task: none of the fields that used to trigger validation.
            for key in solar_state.APPROVAL_KEYS:
                store.task_unset(task_id, key)
        approval = _approval(store, task_id)
    run = _run(env, task_id, token)
    assert run.returncode == 1, run.stdout + run.stderr
    with solar_state.session() as store:
        task = store.task_get(task_id)
        assert task["status"] == "error" and "error_code: continuation_policy_removed" in task["body"]
        assert _approval(store, task_id) == approval                      # nothing was rewritten
        events = [row["event"] for row in store.audit_rows()]
        assert "review_preparation_required" not in events and "task_approval_withdrawn" not in events
        assert store.conn.execute("SELECT first_claim_at FROM continuations").fetchone()[0]    # the marker stays
        with pytest.raises(solar_state.ContinuationError):                # and nothing re-admits it
            store.task_requeue(task_id)


def test_a_missing_first_claim_marker_is_never_executed(tmp_path):
    task_id, token, env = _admitted(tmp_path)
    with solar_state.session() as store:
        store.conn.execute("UPDATE continuations SET first_claim_at = NULL")
    run = _run(env, task_id, token)
    with solar_state.session() as store:
        task = store.task_get(task_id)
        assert task["status"] == "error" and "continuation_first_claim_missing" in task["body"]
    assert run.returncode == 1
