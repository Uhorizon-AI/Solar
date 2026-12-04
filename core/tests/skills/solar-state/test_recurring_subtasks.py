"""A recurring parent resumes the open subtask batch and isolates the next occurrence."""
import json
import sys
from datetime import datetime, timezone

import solar_state

MONDAY = datetime(2026, 12, 7, 8, 45, tzinfo=timezone.utc)
MONDAY_NOON = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
TUESDAY_LATE = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
TUESDAY_WINDOW = datetime(2026, 12, 8, 8, 50, tzinfo=timezone.utc)
WEDNESDAY = datetime(2026, 12, 9, 8, 45, tzinfo=timezone.utc)


def _writer(ready, tmp_path, monkeypatch):
    del ready
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv("SOLAR_WORKSPACE", str(workspace))
    monkeypatch.setattr(sys, "platform", "darwin")
    access = dict(version=1, mode="write", scopes=[str(workspace)], resources=[])
    scope = dict(object="weekly report", scope="Update approved workspace reports",
                 effect="Local report files")
    templates = [dict(key="area-0", title="Area 0", instructions="Update report 0.", inputs=[])]
    policy = dict(version=2, max_children=1, providers=["claude"], templates=templates,
                  max_access=access, **scope)
    fields = dict(title="Parent", provider="claude", access_policy=json.dumps(access),
                  subtask_policy=json.dumps(policy), recurring="true", scheduled_time="08:45",
                  scheduled_weekdays="1,2,3,4,5", scheduled_timezone="UTC", **scope)
    return fields, policy


def _declarations(policy):
    return [dict(title=item["title"], body=item["instructions"], provider="claude")
            for item in policy["templates"]]


def _parent(store, fields):
    parent = store.task_create([(key, json.dumps(value)) for key, value in fields.items()],
                               "Select the report, then synthesize.\n", status="draft")
    store.task_approve(parent)
    return parent


def _finish_child(store, child_id, *, fail=False, cancel=False):
    claim = store.task_claim_detail(child_id, "child")
    assert claim["claimed"], claim
    if cancel:
        assert store.task_complete(child_id, cancelled=True, token=claim["token"]) == "cancelled"
    elif fail:
        store.task_fail(child_id, "## Execution Error\n- error_code: child_failed\n- error: no\n",
                        token=claim["token"])
    else:
        store.task_complete(child_id, token=claim["token"])


def _stamp_at(store, task_id, moment):
    """The production stamp uses wall time. Tests pin it to the simulated occurrence."""
    assert store.stamp_recurring_occurrence(task_id) is True
    store.task_set(task_id, "recurring_last_run", json.dumps(moment.strftime("%Y-%m-%dT%H:%M:%SZ")))


def _phase1(store, parent, policy, moment):
    claimed = store.task_claim_next_detail("worker", now=moment)
    assert claimed["task"] and claimed["task"]["id"] == parent, claimed
    _stamp_at(store, parent, moment)
    token = claimed["token"]
    children = store.materialize_children(parent, _declarations(policy), token=token)
    again = store.materialize_children(parent, _declarations(policy), token=token)
    assert again == children
    store.task_await(parent, [child["id"] for child in children], token=token)
    return children


def _resume(store, parent, moment, last_run):
    waiting = {item["id"]: item["reason"] for item in store.queue_waits(now=moment)}
    assert waiting[parent] is None, waiting
    claimed = store.task_claim_next_detail("resume", now=moment)
    assert claimed["task"] and claimed["task"]["id"] == parent, claimed
    assert store.stamp_recurring_occurrence(parent) is False
    assert store.task_field(parent, "recurring_last_run") == last_run
    return claimed["token"]


def _results(store, parent, text):
    body = store.task_get(parent)["body"]
    store.task_set_body(parent, body.rstrip() + f"\n\n## Subtask results\n\n{text}\n")


def test_two_occurrences_isolate_the_batch_and_resume_outside_the_window(ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    with solar_state.session(ready, auto_backup=False) as store:
        parent = _parent(store, fields)
        first = _phase1(store, parent, policy, MONDAY)
        last_run = store.task_field(parent, "recurring_last_run")
        _finish_child(store, first[0]["id"])
        token = _resume(store, parent, MONDAY_NOON, last_run)
        assert store.synthesis_begin(parent, token=token) is True
        _results(store, parent, "alpha from the first child")
        assert store.task_complete(parent, token=token) == "queued"
        assert store.task_field(parent, "recurring_run_count") == "1"
        assert store.task_field(parent, "subtask_ids") is None
        assert store.task_field(parent, "subtask_synthesis_started") is None
        assert "alpha from the first child" not in store.task_get(parent)["body"]
        assert "Select the report" in store.task_get(parent)["body"]
        assert store.subtask_plan_text(parent) is None
        assert store.task_field(parent, "recurring_last_run") == last_run
        retired = [row["child_key"] for row in store.conn.execute(
            "SELECT child_key FROM task_authorizations WHERE parent_id = ?", (parent,))]
        assert retired == [f"#retired.1.{first[0]['key']}"]
        assert {row["child_id"] for row in store.task_children(parent)} == {first[0]["id"]}

        assert store.task_claim_next_detail("worker", now=TUESDAY_LATE)["task"] is None
        second_claim = store.task_claim_next_detail("worker", now=WEDNESDAY)
        assert second_claim["task"]["id"] == parent
        _stamp_at(store, parent, WEDNESDAY)
        assert store.task_field(parent, "recurring_last_run") != last_run
        second = store.materialize_children(parent, _declarations(policy), token=second_claim["token"])
        assert second[0]["id"] != first[0]["id"]
        assert store.task_field(parent, "subtask_ids").endswith(second[0]["id"])
        assert "alpha from the first child" not in store.task_get(parent)["body"]
        store.task_await(parent, [second[0]["id"]], token=second_claim["token"])
        _finish_child(store, second[0]["id"])
        resumed = _resume(store, parent, WEDNESDAY, store.task_field(parent, "recurring_last_run"))
        assert store.synthesis_begin(parent, token=resumed) is True
        _results(store, parent, "beta from the second child")
        assert store.task_complete(parent, token=resumed) == "queued"
        assert store.task_field(parent, "recurring_run_count") == "2"
        assert "beta from the second child" not in store.task_get(parent)["body"]
        assert {row["child_id"] for row in store.task_children(parent)} == {first[0]["id"], second[0]["id"]}
        assert len(store.task_list()) == 3


def test_resume_inside_the_next_window_does_not_consume_that_occurrence(ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    with solar_state.session(ready, auto_backup=False) as store:
        parent = _parent(store, fields)
        first = _phase1(store, parent, policy, MONDAY)
        monday_run = store.task_field(parent, "recurring_last_run")
        _finish_child(store, first[0]["id"])
        token = _resume(store, parent, TUESDAY_WINDOW, monday_run)
        assert store.synthesis_begin(parent, token=token) is True
        assert store.task_complete(parent, token=token) == "queued"
        nxt = store.task_claim_next_detail("worker", now=TUESDAY_WINDOW)
        assert nxt["task"]["id"] == parent
        _stamp_at(store, parent, TUESDAY_WINDOW)
        assert store.task_field(parent, "recurring_last_run") != monday_run
        assert store.task_field(parent, "subtask_ids") is None


def test_failed_and_cancelled_children_still_resume_synthesis(ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    with solar_state.session(ready, auto_backup=False) as store:
        for outcome in ("fail", "cancel"):
            parent = _parent(store, dict(fields, title=f"Parent {outcome}"))
            children = _phase1(store, parent, policy, MONDAY)
            last_run = store.task_field(parent, "recurring_last_run")
            _finish_child(store, children[0]["id"], fail=outcome == "fail", cancel=outcome == "cancel")
            token = _resume(store, parent, TUESDAY_LATE, last_run)
            assert store.synthesis_begin(parent, token=token) is True
            status = store.task_status(children[0]["id"])
            assert status == ("error" if outcome == "fail" else "cancelled")
            assert store.task_complete(parent, token=token) == "queued"


def test_continuation_keeps_approval_authorization_cancellation_capacity_and_dependencies(
        ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    with solar_state.session(ready, auto_backup=False) as store:
        parent = _parent(store, fields)
        children = _phase1(store, parent, policy, MONDAY)
        last_run = store.task_field(parent, "recurring_last_run")
        _finish_child(store, children[0]["id"])

        store.task_set(parent, "approved_consent", json.dumps("client"))
        store.task_unset(parent, "run_authorized_digest")
        refused = store.task_claim_detail(parent, "worker", now=MONDAY_NOON)
        assert refused == dict(claimed=False, reason="awaiting_approval")
        store.task_authorize_run(parent, expected_row_version=store.task_get(parent)["row_version"])

        other = store.task_create([("title", json.dumps("Other")), ("priority", "high"),
                                   ("scheduled_time", json.dumps("now"))],
                                  "\n# Other\n", status="queued")
        held = store.task_claim_next_detail("worker", now=MONDAY_NOON)
        assert held["task"]["id"] == other
        assert store.task_status(parent) == "queued"
        assert store.task_field(parent, "recurring_last_run") == last_run
        store.task_complete(other, token=held["token"])

        blocker = store.task_create([("title", json.dumps("Blocker"))], "\n# Blocker\n", status="queued")
        store.task_set(parent, "blocked_by_task_ids", json.dumps(f"{children[0]['id']},{blocker}"))
        refused = store.task_claim_detail(parent, "worker", now=MONDAY_NOON)
        assert refused == dict(claimed=False, reason="blocked_by_dependency")
        store.task_set(parent, "blocked_by_task_ids", json.dumps(children[0]["id"]))
        taken = store.task_claim_detail(blocker, "worker")
        assert taken["claimed"], taken
        store.task_complete(blocker, token=taken["token"])

        store.task_set_body(parent, "Do something the approval does not cover.\n")
        refused = store.task_claim_detail(parent, "worker", now=MONDAY_NOON)
        assert refused["claimed"] is False and refused["reason"] in ("mismatch", "absent", "legacy")
        store.task_set_body(parent, "Select the report, then synthesize.\n")

        store.cancellation_request(parent)
        refused = store.task_claim_detail(parent, "worker", now=MONDAY_NOON)
        assert refused == dict(claimed=False, reason="cancellation_requested")
        claimed = store.task_claim_next_detail("worker", now=MONDAY_NOON)
        assert claimed["task"] is None or claimed["task"]["id"] != parent
        assert store.task_status(parent) == "cancelled"
        assert store.task_field(parent, "recurring_last_run") == last_run


def test_interrupted_synthesis_is_not_replayed_or_counted_as_the_next_occurrence(
        ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    with solar_state.session(ready, auto_backup=False) as store:
        parent = _parent(store, fields)
        children = _phase1(store, parent, policy, MONDAY)
        last_run = store.task_field(parent, "recurring_last_run")
        _finish_child(store, children[0]["id"])
        token = _resume(store, parent, MONDAY_NOON, last_run)
        assert store.synthesis_begin(parent, token=token) is True
        assert store.synthesis_begin(parent, token=token) is False
        store.task_release(parent, "resume", token=token)
        assert store.task_claim_next_detail("worker", now=WEDNESDAY)["task"] is None
        reason = {item["id"]: item["reason"] for item in store.queue_waits(now=WEDNESDAY)}[parent]
        assert reason == "subtask_synthesis_uncertain"
        assert store.task_field(parent, "recurring_last_run") == last_run
        manual = store.task_claim_detail(parent, "manual", stamp_last_run=True, now=WEDNESDAY)
        assert manual["claimed"], manual
        assert store.task_field(parent, "recurring_last_run") == last_run
        assert store.synthesis_begin(parent, token=manual["token"]) is False
        assert store.task_field(parent, "recurring_run_count") in (None, "0")


def test_one_off_and_plain_recurring_tasks_keep_their_previous_behavior(ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    with solar_state.session(ready, auto_backup=False) as store:
        one_off_fields = dict(fields, recurring="false", scheduled_time="08:45")
        one_off = _parent(store, one_off_fields)
        claimed = store.task_claim_next_detail("worker", now=MONDAY)
        assert claimed["task"]["id"] == one_off
        children = store.materialize_children(one_off, _declarations(policy), token=claimed["token"])
        store.task_await(one_off, [children[0]["id"]], token=claimed["token"])
        _finish_child(store, children[0]["id"])
        resumed = store.task_claim_next_detail("worker", now=MONDAY_NOON)
        assert resumed["task"]["id"] == one_off
        assert store.synthesis_begin(one_off, token=resumed["token"]) is True
        _results(store, one_off, "one-off result")
        assert store.task_complete(one_off, token=resumed["token"]) == "completed"
        assert store.task_field(one_off, "subtask_ids")
        assert "one-off result" in store.task_get(one_off)["body"]
        assert store.subtask_plan_text(one_off)
        assert store.conn.execute(
            "SELECT child_key FROM task_authorizations WHERE parent_id = ?", (one_off,)).fetchone()[0] == "area-0"

        plain = store.task_create(
            [("title", json.dumps("Plain")), ("recurring", json.dumps("true")),
             ("scheduled_time", json.dumps("08:45")), ("scheduled_weekdays", json.dumps("1,2,3,4,5")),
             ("scheduled_timezone", json.dumps("UTC"))],
            "\n# Plain\n\nRun.\n", status="queued")
        first = store.task_claim_next_detail("worker", now=MONDAY)
        assert first["task"]["id"] == plain
        _stamp_at(store, plain, MONDAY)
        assert store.task_complete(plain, token=first["token"]) == "queued"
        assert store.task_field(plain, "recurring_run_count") == "1"
        assert store.task_claim_next_detail("worker", now=MONDAY_NOON)["task"] is None
        second = store.task_claim_next_detail("worker", now=WEDNESDAY)
        assert second["task"]["id"] == plain
        _stamp_at(store, plain, WEDNESDAY)
        assert store.task_complete(plain, token=second["token"]) == "queued"
        assert store.task_field(plain, "recurring_run_count") == "2"
        assert store.conn.execute(
            "SELECT 1 FROM audit WHERE event = 'subtask_batch_closed' AND json_extract(row, '$.task_id') = ?",
            (plain,)).fetchone() is None

        bare = store.task_create(
            [("title", json.dumps("Bare one-off")), ("scheduled_time", json.dumps("08:45")),
             ("scheduled_timezone", json.dumps("UTC"))],
            "\n# Bare one-off\n\nRun once.\n", status="queued")
        assert store.task_claim_next_detail("worker", now=MONDAY_NOON)["task"] is None
        assert {item["id"]: item["reason"] for item in store.queue_waits(now=MONDAY_NOON)}[bare] == "outside_schedule"


def test_closing_removes_child_headings_inside_subtask_results(ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    with solar_state.session(ready, auto_backup=False) as store:
        parent = _parent(store, fields)
        children = _phase1(store, parent, policy, MONDAY)
        _finish_child(store, children[0]["id"])
        token = _resume(store, parent, MONDAY_NOON, store.task_field(parent, "recurring_last_run"))
        assert store.synthesis_begin(parent, token=token) is True
        _results(store, parent, "## Hallazgos\n\nnested finding\n\n## Result\n\nkeep the result\n")
        assert store.task_complete(parent, token=token) == "queued"
        body = store.task_get(parent)["body"]
        assert "## Subtask results" not in body
        assert "Hallazgos" not in body and "nested finding" not in body
        assert "## Result" in body and "keep the result" in body
        assert "Select the report" in body


def test_a_live_key_shaped_like_retired_dot_number_still_isolates(ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    policy["templates"][0]["key"] = "retired.1.area"
    fields["subtask_policy"] = json.dumps(policy)
    with solar_state.session(ready, auto_backup=False) as store:
        parent = _parent(store, fields)
        first = _phase1(store, parent, policy, MONDAY)
        _finish_child(store, first[0]["id"])
        token = _resume(store, parent, MONDAY_NOON, store.task_field(parent, "recurring_last_run"))
        assert store.synthesis_begin(parent, token=token) is True
        assert store.task_complete(parent, token=token) == "queued"
        stored = [row["child_key"] for row in store.conn.execute(
            "SELECT child_key FROM task_authorizations WHERE parent_id = ?", (parent,))]
        assert stored == ["#retired.1.retired.1.area"]
        second_claim = store.task_claim_next_detail("worker", now=WEDNESDAY)
        assert second_claim["task"]["id"] == parent
        second = store.materialize_children(parent, _declarations(policy), token=second_claim["token"])
        assert second[0]["id"] != first[0]["id"]
        assert second[0]["key"] == "retired.1.area"


def test_an_open_batch_keeps_its_stamp_when_run_authorization_expires(ready, tmp_path, monkeypatch):
    fields, policy = _writer(ready, tmp_path, monkeypatch)
    stamps = {"at": "2026-12-07T12:00:00Z"}
    monkeypatch.setattr(solar_state, "_now", lambda: stamps["at"])
    with solar_state.session(ready, auto_backup=False) as store:
        parent = _parent(store, fields)
        children = _phase1(store, parent, policy, MONDAY)
        last_run = store.task_field(parent, "recurring_last_run")
        _finish_child(store, children[0]["id"])
        store.task_set(parent, "approved_consent", json.dumps("client"))
        store.task_unset(parent, "run_authorized_digest")
        waiting = store.task_claim_detail(parent, "worker", now=MONDAY_NOON)
        assert waiting == dict(claimed=False, reason="awaiting_approval")
        assert store.task_field(parent, "recurring_last_run") == last_run
        stamps["at"] = "2026-12-11T12:00:00Z"
        expired = store.task_claim_detail(
            parent, "worker", now=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
        assert expired == dict(claimed=False, reason="approval_wait_expired")
        assert store.task_field(parent, "recurring_last_run") == last_run
        store.task_authorize_run(parent, expected_row_version=store.task_get(parent)["row_version"])
        token = _resume(store, parent, WEDNESDAY, last_run)
        assert store.synthesis_begin(parent, token=token) is True
        assert store.task_complete(parent, token=token) == "queued"
        nxt = store.task_claim_next_detail("worker", now=WEDNESDAY)
        assert nxt["task"]["id"] == parent
