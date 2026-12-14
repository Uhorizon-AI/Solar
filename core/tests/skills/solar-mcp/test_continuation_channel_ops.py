"""The question reaching the chat, the log it joins, and the terminal path (`solar approve`)."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROUTER = Path(__file__).resolve().parents[3] / "skills" / "solar-router" / "scripts"
if str(ROUTER) not in sys.path:
    sys.path.insert(0, str(ROUTER))

import conversation_log
import operations
import operator_approve as op
import solar_state
from mcp_helpers import call, execute, run
from test_continuation_operations import prepare, prepare_args  # noqa: F401  (also the `env` fixture)
from test_continuation_operations import env  # noqa: F401
from test_operator_approve import terminal
from test_telegram_send_gate import stubbed_send  # noqa: F401

CLIENT_CONSENT = True      # prepare runs as it ships: on the client's own permission


@pytest.fixture
def sender(stubbed_send, monkeypatch):  # noqa: F811
    """Replace the stub with one that behaves like the real script: it prints the message id on request."""
    sent = []

    def fake_run(cmd, **kwargs):
        if not any("send_telegram.sh" in str(part) for part in cmd):
            return real(cmd, **kwargs)
        env = kwargs.get("env", {})
        sent.append(dict(text=cmd[-1], chat=env.get("TELEGRAM_CHAT_ID"), mode=env.get("TELEGRAM_PARSE_MODE")))
        out = "OK: message sent to Telegram chat 4242.\n"
        if env.get("SOLAR_TELEGRAM_PRINT_MESSAGE_ID") == "1":
            out += "MESSAGE_ID: 777\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    real = subprocess.run
    monkeypatch.setattr(operations.subprocess, "run", fake_run)
    return sent


def log_lines(chat="4242"):
    path = conversation_log.conversation_file(conversation_log.session_id("telegram", chat))
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_a_question_is_sent_once_to_the_configured_chat_and_recorded(env, sender):
    first = prepare(question="Ship the weekly report?")
    assert first["notice"]["status"] == "sent" and first["notice"]["message_ref"] == "777"
    assert len(sender) == 1 and sender[0]["chat"] == "4242" and sender[0]["mode"] == "none"
    assert "Ship the weekly report?" in sender[0]["text"] and "proposal-1" in sender[0]["text"]
    assert "Object: report" in sender[0]["text"] and "Effect: one file" in sender[0]["text"]
    again = prepare(question="Ship the weekly report?")
    assert again["created"] is False and again["notice"]["status"] == "already_sent"
    assert len(sender) == 1
    with solar_state.session() as store:
        asked = store.continuation_open_questions("telegram", "4242")
        assert [w["message_ref"] for w in asked] == ["777"]
        audit = store.audit_rows("telegram_sent")
    assert audit and audit[-1]["channel"] == "continuation" and "text" not in audit[-1]
    assert [(line["role"], "Ship the weekly report?" in line["text"]) for line in log_lines()] == [("assistant", True)]


def test_a_sent_question_whose_message_id_cannot_be_read_says_it_is_unlinked(env, stubbed_send, monkeypatch):
    real = subprocess.run

    def no_id(cmd, **kwargs):
        if any("send_telegram.sh" in str(part) for part in cmd):
            return subprocess.CompletedProcess(cmd, 0, "OK: message sent to Telegram chat 4242.\n", "")
        return real(cmd, **kwargs)

    monkeypatch.setattr(operations.subprocess, "run", no_id)
    result = prepare(question="Ship it?")
    assert result["notice"]["status"] == "sent_unlinked" and "native form" in result["notice"]["reason"]
    with solar_state.session() as store:
        assert store.continuation_open_questions("telegram", "4242") == []


def test_without_a_question_nothing_is_sent(env, sender):
    result = prepare()
    assert "notice" not in result and sender == []


def test_a_chat_that_is_not_configured_leaves_the_wait_intact(env, monkeypatch):
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    result = prepare(question="Ship it?")
    assert result["state"] == "waiting" and result["notice"]["status"] in ("not_configured", "failed")
    with solar_state.session() as store:
        assert store.continuation_pending()[0]["question"] == "Ship it?"
        assert store.continuation_open_questions("telegram", "4242") == []


def test_a_failing_sender_never_fails_the_preparation(env, stubbed_send, monkeypatch):
    real = subprocess.run

    def broken(cmd, **kwargs):
        if any("send_telegram.sh" in str(part) for part in cmd):
            return subprocess.CompletedProcess(cmd, 1, "", "network down")
        return real(cmd, **kwargs)

    monkeypatch.setattr(operations.subprocess, "run", broken)
    result = prepare(question="Ship it?")
    assert result["created"] and result["notice"]["status"] == "uncertain"
    assert log_lines() == []


def test_a_plain_telegram_send_joins_the_conversation_log(solar_env, stubbed_send):
    operations._do_telegram_send(dict(text="Deploy finished", chat_id="4242"), channel="cli", tty="/dev/x", user="u")
    assert log_lines() == [dict(role="assistant", text="Deploy finished")]


def test_the_log_name_is_the_one_the_router_reads(solar_env):
    """The router fixes its runtime root when it is imported, so the shared part is compared: the file name."""
    import router
    for chat in ("4242", "-100123", "weird chat/..:id"):
        session = conversation_log.session_id("telegram", chat)
        theirs = router.conversation_file(router.conversation_key(session, "x"))
        assert theirs.name == conversation_log.conversation_file(session).name
        assert theirs.parent.name == conversation_log.conversation_file(session).parent.name == "conversations"


# -- solar approve ---------------------------------------------------------------------------------------

def test_pending_lists_undecided_waits_and_needs_no_terminal(env, capsys):
    prepare(question="Ship it?")
    assert op.main(["x", "--pending"]) == 0
    shown = capsys.readouterr().out
    assert "1 decision(s) pending" in shown and "Send the report" in shown and "question: Ship it?" in shown
    assert "solar approve continuation.resolve" in shown


def test_pending_says_so_when_nothing_waits(env, capsys):
    assert op.main(["x", "--pending"]) == 0
    assert "No pending actions." in capsys.readouterr().out


def test_pending_lists_each_execution_wait_with_a_review_command(env, capsys, monkeypatch):
    monkeypatch.setenv(solar_state.APPROVAL_WAIT_ENV, "72")
    runs = [run("task.create", dict(title=title, instructions="Write the report.", queue=True))
            for title in ("First report", "Second report")]
    with solar_state.read_session() as store:
        before = store.audit_rows()
    assert op.main(["x", "--pending"]) == 0
    shown = capsys.readouterr().out
    assert "2 run authorization(s) pending" in shown
    assert "No pending actions." not in shown
    assert shown.count("authorize before") == 2
    for task in runs:
        assert f"solar approve task.authorize_run -- {task['id']}" in shown
    with solar_state.read_session() as store:
        assert store.audit_rows() == before
        assert all(store.task_get(task["id"])["row_version"] == task["row_version"] for task in runs)


def test_pending_shows_both_wait_types_and_removes_only_the_resolved_entry(env, capsys):
    prepare(question="Ship it?")
    task = run("task.create", dict(title="Daily metric", instructions="Write the metric.", queue=True))
    assert op.main(["x", "--pending"]) == 0
    shown = capsys.readouterr().out
    assert "1 run authorization(s) pending" in shown and "1 decision(s) pending" in shown
    assert "Ship it?" in shown and "Daily metric" in shown
    outcome, error = execute("task.authorize_run", dict(task_id=task["id"], expected_row_version=task["row_version"]))
    assert not error, outcome
    assert op.main(["x", "--pending"]) == 0
    shown = capsys.readouterr().out
    assert "1 decision(s) pending" in shown and task["id"] not in shown


def test_pending_lists_recurring_tasks_before_the_next_wait_has_dates(env, capsys, monkeypatch):
    task = run("task.create", dict(title="Daily metric", instructions="Write the metric."))
    planned = run("task.schedule", dict(task_id=task["id"], expected_row_version=task["row_version"],
                                       scheduled_time="10:00", scheduled_timezone="Europe/Madrid", recurring=True))
    with solar_state.session() as store:
        store.task_set(task["id"], "recurring_last_run", json.dumps("2026-01-01T10:00:00Z"))
        row_version = store.task_get(task["id"])["row_version"]
    assert row_version > planned["row_version"]
    run("task.approve", dict(task_id=task["id"], expected_row_version=row_version))
    monkeypatch.setenv(solar_state.APPROVAL_WAIT_ENV, "1")
    assert op.main(["x", "--pending"]) == 0
    shown = capsys.readouterr().out
    assert f"solar approve task.authorize_run -- {task['id']}" in shown
    assert "since" not in shown and "authorize before" not in shown


def test_pending_ignores_expired_run_authorizations_without_retiring_them(env, capsys, monkeypatch):
    monkeypatch.setenv(solar_state.APPROVAL_WAIT_ENV, "1")
    task = run("task.create", dict(title="Old report", instructions="Write the report.", queue=True))
    future = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr(solar_state, "_wait_now", lambda: future)
    assert op.main(["x", "--pending"]) == 0
    assert capsys.readouterr().out.strip() == "No pending actions."
    with solar_state.read_session() as store:
        assert store.task_status(task["id"]) == "queued"
        assert not store.audit_rows("approval_wait_expired")


def test_pending_explains_where_to_add_an_optional_comment(env, capsys):
    made = prepare()
    assert op.main(["x", "--pending"]) == 0
    assert '--comment "..." before --' in capsys.readouterr().out
    args = op._parser().parse_args(["continuation.resolve", "--comment", "See notes", "--", made["task_id"], "approve"])
    assert args.comment == "See notes"


def test_the_terminal_records_a_decision_with_its_own_path_and_queues_nothing(env, monkeypatch):
    made = prepare()
    out = terminal(monkeypatch)
    assert op.main(["x", "continuation.resolve", made["task_id"][:8], "approve", "--comment", "seen it"]) == 0
    assert "Type yes" in out.getvalue() and made["task_id"] in out.getvalue()
    with solar_state.session() as store:
        view = store.continuation_view(made["task_id"])
        receipt = json.loads(store.conn.execute("SELECT receipt FROM continuation_receipts").fetchone()[0])
        assert view["state"] == "approved" and store.task_status(made["task_id"]) == "draft"
    assert receipt["via"] == "operator_cli" and receipt["comment"] == "seen it"
    row = [r for r in store_audit("continuation_resolved")][-1]
    assert row["via"] == "operator_cli" and row["channel"] == "cli"


def store_audit(event):
    with solar_state.session() as store:
        return store.audit_rows(event)


@pytest.mark.parametrize("answer", ["no\n", "YES\n", ""])
def test_anything_but_yes_decides_nothing(env, monkeypatch, answer):
    made = prepare()
    terminal(monkeypatch, answer=answer)
    assert op.main(["x", "continuation.resolve", made["task_id"], "reject"]) == 1
    with solar_state.session() as store:
        assert store.continuation_view(made["task_id"])["state"] == "waiting"


def test_without_a_terminal_the_decision_is_refused(env, monkeypatch, capsys):
    made = prepare()
    monkeypatch.setattr(op, "open_terminal", lambda: (_ for _ in ()).throw(op.Refused("no controlling terminal")))
    assert op.main(["x", "continuation.resolve", made["task_id"], "approve"]) != 0
    with solar_state.session() as store:
        assert store.continuation_view(made["task_id"])["state"] == "waiting"


def test_a_decision_already_recorded_is_not_overwritten_from_the_terminal(env, monkeypatch, capsys):
    made = prepare()
    terminal(monkeypatch)
    assert op.main(["x", "continuation.resolve", made["task_id"], "reject"]) == 0
    terminal(monkeypatch)
    assert op.main(["x", "continuation.resolve", made["task_id"], "approve"]) != 0
    assert "already" in capsys.readouterr().err
    with solar_state.session() as store:
        assert store.continuation_view(made["task_id"])["state"] == "rejected"


def test_a_notice_is_not_sent_for_a_wait_whose_task_no_longer_matches(env, sender):
    made = prepare()                                   # no question yet: nothing sent
    with solar_state.session() as store:
        store.conn.execute("UPDATE continuations SET question = 'Ship it?' WHERE task_id = ?", (made["task_id"],))
        with solar_state._transaction(store.conn) as conn:
            conn.execute("UPDATE tasks SET body = body || 'changed' WHERE id = ?", (made["task_id"],))
    import continuation_notice
    result = continuation_notice.send_question(made["task_id"])
    assert result["status"] == "not_waiting" and sender == []


def test_the_gate_text_names_the_terminal_and_the_chat(env):
    import mcp_gate
    from test_telegram_send_gate import registry
    verdict = mcp_gate.preflight("continuation.resolve", {}, registry())
    assert "solar approve continuation.resolve" in verdict.reason


def test_concurrent_attempt_cannot_send_while_the_winner_is_on_the_network(env, sender, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import continuation_notice

    started, release = Event(), Event()
    fake = subprocess.run

    def slow(cmd, **kwargs):
        if any("send_telegram.sh" in str(part) for part in cmd):
            started.set()
            assert release.wait(5)
        return fake(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", slow)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(prepare, question="Ship?")
        try:
            assert started.wait(5)
            with solar_state.session() as store:
                task_id = store.continuation_pending()[0]["task_id"]
            assert continuation_notice.send_question(task_id)["status"] == "uncertain"
        finally:
            release.set()
        assert future.result()["notice"]["status"] == "sent"
    assert len(sender) == 1


@pytest.mark.parametrize("failure", ["timeout", "record", "launch"])
def test_restart_after_failed_attempt(env, sender, monkeypatch, failure):
    fake = subprocess.run

    def interrupted(cmd, **kwargs):
        if any("send_telegram.sh" in str(part) for part in cmd):
            if failure == "launch":
                raise FileNotFoundError()
            fake(cmd, **kwargs)
            raise subprocess.TimeoutExpired(cmd, 60)
        return fake(cmd, **kwargs)

    def disk_error(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        if failure == "record":
            patch.setattr(solar_state.Session, "continuation_finish_question", disk_error)
        else:
            patch.setattr(subprocess, "run", interrupted)
        first = prepare(question="Ship?")
    again = prepare(question="Ship?")
    assert first["task_id"] == again["task_id"] and not again["created"]
    assert len(sender) == 1
    assert first["notice"]["status"] == ("failed" if failure == "launch" else "uncertain")
    assert again["notice"]["status"] == ("sent" if failure == "launch" else "uncertain")
    with solar_state.session() as store:
        assert len(store.continuation_pending()) == 1
        assert bool(store.continuation_open_questions("telegram", "4242")) == (failure == "launch")


@pytest.mark.parametrize("action", ["archive", "approve_archive", "queued_archive", "queued_cancel"])
def test_retired_before_claim_across_all_views(env, sender, action):
    import continuation_notice
    from test_continuation_operations import native, resolve_args, view, run, search, stored

    task_id = prepare()["task_id"]
    with solar_state.session() as store:
        store.conn.execute("UPDATE continuations SET question = 'Ship?' WHERE task_id = ?", (task_id,))
    if action != "archive":
        native(resolve_args(task_id))
    if action.startswith("queued"):
        run("task.approve", dict(task_id=task_id, expected_row_version=stored(task_id)["row_version"]))
    with solar_state.session() as store:
        if action == "queued_cancel":
            store.task_cancel(task_id)
        else:
            store.task_archive(task_id, expected_row_version=store.task_get(task_id)["row_version"], reason="done")
        assert not store.continuation_pending()
    for surface in ("detail", "status", "continuation"):
        wait = search(scope="tasks", task_id=task_id, view=surface)["continuation"]
        assert wait["condition"] == "retired" and wait["reason"] == "continuation_retired"
        assert not wait["ready"] and wait["next_owner"] == "planet"
    if action != "archive":
        assert view(task_id, decision_key="decision-1")["receipt"]["receipt"]["outcome"] == "approve"
    assert continuation_notice.send_question(task_id)["status"] == "not_waiting" and not sender


def test_expired_notice_is_not_sent(env, sender, monkeypatch):
    monkeypatch.setattr(solar_state, "_continuation_expired", lambda row: True)
    assert prepare(question="Ship?")["notice"]["status"] == "not_waiting"
    assert not sender


def test_pending_and_operation_are_mutually_exclusive(monkeypatch, capsys):
    monkeypatch.setattr(op, "pending", lambda: pytest.fail("must reject before listing"))
    with pytest.raises(SystemExit) as exc:
        op.main(["operator", "--pending", "continuation.resolve", "example-id", "approve"])
    assert exc.value.code == 2 and "--pending cannot be combined" in capsys.readouterr().err


def test_definite_rejection_allows_a_later_attempt(env, sender, monkeypatch):
    fake = subprocess.run

    def reject(cmd, **kwargs):
        if any("send_telegram.sh" in str(part) for part in cmd):
            return subprocess.CompletedProcess(cmd, 80, "", "rejected")
        return fake(cmd, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", reject)
        first = prepare(question="Ship?")
    assert first["notice"]["status"] == "failed"
    again = prepare(question="Ship?")
    assert first["task_id"] == again["task_id"] and again["notice"]["status"] == "sent"
    assert len(sender) == 1


def test_unpersisted_rejection_never_promises_a_retry(env, sender, monkeypatch):
    fake = subprocess.run

    def reject(cmd, **kwargs):
        if any("send_telegram.sh" in str(part) for part in cmd):
            return subprocess.CompletedProcess(cmd, 80, "", "rejected")
        return fake(cmd, **kwargs)

    def disk_error(self, attempt, *, sent):
        assert not sent
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", reject)
        patch.setattr(solar_state.Session, "continuation_finish_question", disk_error)
        first = prepare(question="Ship?")
    again = prepare(question="Ship?")
    assert first["notice"]["status"] == again["notice"]["status"] == "uncertain"
    assert first["task_id"] == again["task_id"] and not sender
    with solar_state.session() as store:
        assert store.conn.execute("SELECT delivery FROM continuation_messages").fetchone()[0] == "uncertain"
        assert store.task_status(first["task_id"]) == "draft"
