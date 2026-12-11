"""The question reaching the chat, the log it joins, and the terminal path (`solar approve`)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROUTER = Path(__file__).resolve().parents[3] / "skills" / "solar-router" / "scripts"
if str(ROUTER) not in sys.path:
    sys.path.insert(0, str(ROUTER))

import conversation_log
import operations
import operator_approve as op
import solar_state
from mcp_helpers import call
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
    assert result["created"] and result["notice"]["status"] == "failed"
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
    assert "No decision is pending." in capsys.readouterr().out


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
