"""activate.sh, approve.sh and start_next.sh honour the approval the claim checks."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "skills" / "solar-async-tasks" / "scripts"
STATE = Path(__file__).resolve().parents[3] / "skills" / "solar-state" / "scripts"
sys.path.insert(0, str(STATE))

import solar_state  # noqa: E402

from queue_mirror import env_for  # noqa: E402
from recurring_schedule import open_now
from reservation_tokens import token_of


def _env(tmp_path: Path) -> dict:
    return env_for(tmp_path / "runtime" / "async-tasks", {**os.environ, "SOLAR_WORKSPACE": str(tmp_path)})


def _script(env: dict, name: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPTS / name), *args], env=env, text=True,
                          capture_output=True, timeout=60)


def _task(title: str, status: str = "draft", **extra) -> str:
    fields = {"title": json.dumps(title), "priority": "normal",
              "scheduled_time": json.dumps("now"), "recurring": "false", **extra}
    with solar_state.session() as store:
        task_id = store.task_create(list(fields.items()), f"\n# {title}\n\nDo it.\n", status="draft")
        if status == "queued":
            store.task_approve(task_id)
        return task_id


def _values(task_id: str) -> dict:
    with solar_state.session() as store:
        return {k: solar_state.value_of(v) for k, v in store.task_get(task_id)["frontmatter"]}


def _tamper(task_id: str) -> None:
    with solar_state.session() as store:
        store.task_set_body(task_id, store.task_get(task_id)["body"] + "\nAlso do something else.\n")


def test_approve_sh_leaves_a_digest_the_claim_accepts(tmp_path):
    env = _env(tmp_path)
    task_id = _task("From the script")
    done = _script(env, "approve.sh", task_id)
    assert done.returncode == 0, done.stderr
    values = _values(task_id)
    assert values["approved_digest"].startswith("v2:") and values["approved_definition"] == "Do it."
    started = _script(env, "start_next.sh")
    assert started.returncode == 0 and f"[{task_id}]" in started.stdout
    refused = _script(env, "approve.sh", task_id)
    assert refused.returncode != 0 and "approved and queued" not in refused.stdout


def test_activate_sh_approves_claims_and_stamps_a_recurring_run(tmp_path):
    env = _env(tmp_path)
    task_id = _task("Recurring", recurring="true", **open_now())
    done = _script(env, "activate.sh", task_id)
    assert done.returncode == 0 and "Activated" in done.stdout, done.stderr
    values = _values(task_id)
    assert values["status"] == "active" and values["approved_digest"].startswith("v2:")
    assert values["recurring_last_run"]


def test_set_recurring_needs_a_schedule_and_stores_no_interval(tmp_path):
    env = _env(tmp_path)
    bare = _task("Bare")                                     # scheduled_time is "now": no clock time
    refused = _script(env, "set_recurring.sh", bare)
    assert refused.returncode != 0 and "needs a schedule" in refused.stderr
    assert _values(bare)["recurring"] == "false"
    scheduled = _task("Scheduled", scheduled_time=json.dumps("09:00"), scheduled_timezone=json.dumps("UTC"))
    done = _script(env, "set_recurring.sh", scheduled, "5")
    assert done.returncode == 0, done.stderr
    values = _values(scheduled)
    assert values["recurring"] == "true" and values["recurring_max_runs"] == "5"
    assert "recurring_min_interval" not in values


def test_set_recurring_refuses_a_bad_time_or_a_missing_zone(tmp_path):
    env = _env(tmp_path)
    for name, fields in (
        ("25:00", dict(scheduled_time=json.dumps("25:00"), scheduled_timezone=json.dumps("UTC"))),
        ("09:00x", dict(scheduled_time=json.dumps("09:00x"), scheduled_timezone=json.dumps("UTC"))),
        ("no zone", dict(scheduled_time=json.dumps("09:00"))),
    ):
        with pytest.MonkeyPatch.context() as older:      # saved before times were checked
            older.setattr(solar_state, "_check_field", lambda key, value: None)
            task_id = _task(name, **fields)
        refused = _script(env, "set_recurring.sh", task_id)
        assert refused.returncode != 0 and "needs a schedule" in refused.stderr, name
        assert _values(task_id)["recurring"] == "false"


def test_set_recurring_refuses_an_unknown_zone_and_accepts_a_real_one(tmp_path):
    env = _env(tmp_path)
    bad = _task("Bad zone", scheduled_time=json.dumps("09:00"), scheduled_timezone=json.dumps("Nowhere/Land"))
    before = _values(bad)
    refused = _script(env, "set_recurring.sh", bad)
    assert refused.returncode != 0 and "IANA" in refused.stderr
    assert _values(bad) == before and before["recurring"] == "false"
    good = _task("Good zone", scheduled_time=json.dumps("09:00"), scheduled_timezone=json.dumps("Europe/Madrid"))
    assert _script(env, "set_recurring.sh", good).returncode == 0
    assert _values(good)["recurring"] == "true"


def test_activate_fails_when_claim_rejected(tmp_path):
    env = _env(tmp_path)
    task_id = _task("Waits", "queued", blocked_by_task_ids='"nobody"')
    _tamper(task_id)
    before = _values(task_id)
    done = _script(env, "activate.sh", task_id)
    assert done.returncode != 0
    assert "Activated" not in done.stdout
    assert "approval_digest_mismatch" in done.stderr and "reason=mismatch" in done.stderr
    after = _values(task_id)
    assert after["status"] == "queued"
    assert after["blocked_by_task_ids"] == before["blocked_by_task_ids"]   # not released
    with solar_state.session() as store:
        assert store.audit_rows("approval_digest_mismatch")[-1]["task_id"] == task_id


def test_activate_fails_when_the_task_was_taken_meanwhile(tmp_path):
    env = _env(tmp_path)
    task_id = _task("Taken", "queued")
    with solar_state.session() as store:
        assert store.task_claim(task_id, "someone-else")
    done = _script(env, "activate.sh", task_id)
    assert done.returncode == 0 and "already active" in done.stdout    # the existing, explicit case
    with solar_state.session() as store:
        store.task_release(task_id, "someone-else", token=token_of(store, task_id))
        store.task_set(task_id, "approved_digest", '"' + "0" * 64 + '"')
    done = _script(env, "activate.sh", task_id)
    assert done.returncode != 0 and "reason=legacy" in done.stderr


def test_rejected_claim_does_not_stamp_last_run(tmp_path):
    env = _env(tmp_path)
    task_id = _task("Recurring", "queued", recurring="true", **open_now())
    _tamper(task_id)
    assert _script(env, "activate.sh", task_id).returncode != 0
    started = _script(env, "start_next.sh")
    assert started.returncode == 0 and "No tasks ready" in started.stdout
    assert "approval_digest_mismatch" in started.stderr
    values = _values(task_id)
    assert values["status"] == "queued" and "recurring_last_run" not in values


def test_start_next_skips_a_mismatching_task_and_starts_the_next(tmp_path):
    env = _env(tmp_path)
    first = _task("First", "queued", priority='"high"')
    second = _task("Second", "queued")
    _tamper(first)
    started = _script(env, "start_next.sh")
    assert started.returncode == 0 and f"[{second}]" in started.stdout, started.stderr
    assert _values(first)["status"] == "queued"
