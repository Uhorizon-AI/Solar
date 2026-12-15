"""State transitions and approval boundaries for one-off information waits."""

import json

import pytest

import solar_state


@pytest.fixture
def store(ready):
    with solar_state.session(ready, auto_backup=False) as session:
        yield session


def active_task(store, **fields):
    task = store.task_create(
        [("title", '"Prepare a report"'), ("provider", "codex"), ("notify_when", "delivery"), *fields.items()],
        "Prepare a report.", status="draft",
    )
    store.task_approve(task)
    claim = store.task_claim_detail(task, "test-worker")
    assert claim["claimed"]
    return task, claim["token"]


def pause(store, task, token):
    return store.task_input_pause(task, token=token, provider="codex", chat_id="4242",
                                  question="Which months?", checkpoint="A report requires a date range.")


@pytest.mark.parametrize("declaration", ["resources", "access_policy"])
def test_a_task_holding_resources_cannot_pause(store, declaration):
    value = ("report-lock" if declaration == "resources"
             else json.dumps(dict(version=1, mode="read", scopes=[], resources=["report-lock"])))
    task, token = active_task(store, **{declaration: value})
    assert store.task_input_context(task, token=token) is None
    with pytest.raises(solar_state.TransitionRefused, match="not eligible"):
        pause(store, task, token)
    assert store.task_status(task) == "active"
    assert store.task_input_wait(task) is None
    held = store.conn.execute(
        "SELECT name FROM reservation_resources WHERE token = ?", (token,)).fetchall()
    assert [row["name"] for row in held] == ["report-lock"]


def test_a_question_without_a_message_id_stays_ineligible(store):
    task, token = active_task(store)
    assert pause(store, task, token)
    assert store.task_input_wait(task)["state"] == "unlinked"
    assert store.task_input_answer("4242", "900", "901", "October") is None
    assert store.task_claim_detail(task, "test-worker") == dict(claimed=False, reason="awaiting_task_input")
    assert store.task_status(task) == "queued"


def test_a_cancelled_wait_rejects_late_answers(store):
    task, token = active_task(store)
    store.task_input_link(pause(store, task, token), "900")
    digest = store.task_field(task, "approved_digest")
    store.task_cancel(task)
    assert store.task_input_wait(task) is None
    assert store.task_input_answer("4242", "900", "901", "October") == dict(result="closed", task_id=task)
    assert store.task_status(task) == "cancelled"
    assert store.task_field(task, "approved_digest") == digest
    assert store.task_field(task, "run_authorized_digest") is None


def test_an_old_question_cannot_authorize_or_resume_a_new_approval(store):
    task, token = active_task(store)
    store.task_input_link(pause(store, task, token), "900")
    approved_version = store.task_field(task, "approved_row_version")
    store.task_return_to_draft(task, expected_row_version=store.task_get(task)["row_version"])
    store.task_approve(task, consent="client")
    assert store.task_field(task, "approved_row_version") != approved_version
    digest = store.task_field(task, "approved_digest")
    assert store.task_input_answer("4242", "900", "901", "Yes, October") == dict(result="closed", task_id=task)
    assert store.task_input_wait(task) is None
    assert store.task_field(task, "approved_digest") == digest
    assert store.task_field(task, "run_authorized_digest") is None
    assert store.task_claim_detail(task, "test-worker") == dict(claimed=False, reason="awaiting_approval")


def test_a_blank_or_wrong_chat_reply_leaves_the_question_open(store):
    task, token = active_task(store)
    store.task_input_link(pause(store, task, token), "900")
    assert store.task_input_answer("143", "900", "901", "October") is None
    assert store.task_input_answer("4242", "900", "901", " \n ") == dict(result="invalid", task_id=task)
    assert store.task_input_wait(task)["state"] == "waiting"
    assert store.task_input_answer("4242", "900", "902", "October") == dict(result="accepted", task_id=task)


@pytest.mark.parametrize("reply_ref", ["", " ", "0", "0901", "-901", "abc", "١٢"])
def test_a_noncanonical_reply_id_cannot_unblock_a_task(store, reply_ref):
    task, token = active_task(store)
    store.task_input_link(pause(store, task, token), "900")
    digest = store.task_field(task, "approved_digest")
    assert store.task_input_answer("4242", "900", reply_ref, "October") == dict(result="invalid", task_id=task)
    assert store.task_input_wait(task)["state"] == "waiting"
    assert store.task_claim_detail(task, "test-worker") == dict(claimed=False, reason="awaiting_task_input")
    assert store.task_field(task, "approved_digest") == digest
    assert store.task_field(task, "run_authorized_digest") is None
    assert store.task_input_answer("4242", "900", "901", "October") == dict(result="accepted", task_id=task)


@pytest.mark.parametrize("message_ref", ["", "0", "0900", "abc", "١٢"])
def test_a_noncanonical_question_id_leaves_the_wait_unlinked(store, message_ref):
    task, token = active_task(store)
    question = pause(store, task, token)
    assert not store.task_input_link(question, message_ref)
    assert store.task_input_wait(task)["state"] == "unlinked"
    assert store.task_input_answer("4242", message_ref, "901", "October") is None
    assert store.task_claim_detail(task, "test-worker") == dict(claimed=False, reason="awaiting_task_input")
    assert store.task_input_link(question, "900")
    assert store.task_input_wait(task)["state"] == "waiting"


def test_timing_separates_active_human_wait_and_dispatch_delay(store, monkeypatch):
    stamp = "2026-12-15T01:00:"
    seconds = 0
    monkeypatch.setattr(solar_state, "_now", lambda: f"{stamp}{seconds:02d}Z")
    task, token = active_task(store)
    seconds = 3
    store.task_input_link(pause(store, task, token), "900")
    seconds = 20
    assert store.task_input_answer("4242", "900", "901", "October")["result"] == "accepted"
    seconds = 22
    claim = store.task_claim_detail(task, "test-worker")
    assert claim["claimed"]
    seconds = 28
    store.task_complete(task, token=claim["token"])

    timing = store.task_input_timing(task)
    assert (timing["elapsed_ms"], timing["active_ms"], timing["waiting_ms"], timing["other_ms"]) == (
        28000, 9000, 17000, 2000)
    assert [r["duration_ms"] for r in timing["runs"]] == [3000, 6000]
    assert all(r["start_event"] < r["end_event"] for r in timing["runs"])
    assert timing["waits"][0]["answered_at"] == "2026-12-15T01:00:20Z"
    assert store.task_token_usage(task)["attempts"] == []


@pytest.mark.parametrize("wait", [False, True])
def test_lifecycle_clock_stops_at_confirmed_cancellation(store, monkeypatch, wait):
    seconds = 0
    monkeypatch.setattr(solar_state, "_now", lambda: f"2026-12-15T01:00:{seconds:02d}Z")
    task, token = active_task(store)
    if wait:
        seconds = 3
        store.task_input_link(pause(store, task, token), "900")
    seconds = 20
    store.task_cancel(task)
    if not wait:
        assert store.task_status(task) == "active"
        assert store.task_input_timing(task)["ended_at"] is None
        seconds = 28
        assert store.task_complete(task, cancelled=True, token=token) == "cancelled"

    stopped = seconds
    seconds = 40
    timing = store.task_input_timing(task)
    assert timing["ended_at"] == f"2026-12-15T01:00:{stopped:02d}Z"
    assert timing["elapsed_ms"] == stopped * 1000
    assert (timing["active_ms"], timing["waiting_ms"]) == ((3000, 17000) if wait else (28000, 0))
