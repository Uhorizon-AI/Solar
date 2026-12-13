"""A reply on the configured chat answers the question Solar asked there; nothing else changes."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

import pytest

from test_http_n8n_auth import SECRET, _bearer, _http_json, _load_bridge, _n8n_body, _start_server

PROPOSAL = "b" * 64


def _ask(solar_state, workspace: Path, step="step-1", message_ref="900"):
    (workspace / "planets" / "solar").mkdir(parents=True, exist_ok=True)
    with solar_state.session() as store:
        made = store.continuation_prepare(
            planet="solar", work_ref="w", step_id=step, title=f"Report {step}", instructions="Write it.",
            fields=dict(object='"report"', scope='"workspace"', effect='"one file"', planet='"solar"',
                        priority="normal"),
            proposal_ref="p1", proposal_digest=PROPOSAL, question="Ship it?", actor="test")
        attempt = store.continuation_reserve_question(made["task_id"], "456", lambda task, view: view["question"])
        store.continuation_finish_question(attempt["attempt"], sent=True, message_ref=message_ref)
    return made


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    routed: list[Dict[str, Any]] = []

    async def fake_solar(payload):
        routed.append(payload)
        return {"status": "success", "reply_text": "from the router", "decision": {"kind": "direct_reply"},
                "request_id": payload.get("request_id")}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    import solar_state
    workspace = Path(os.environ.get("SOLAR_WORKSPACE") or tmp_path / "gw" / "workspace")
    server, base = _start_server(mod)
    yield mod, base, routed, solar_state, workspace
    server.shutdown()
    server.server_close()


def post(base, **over):
    """The parts form n8n sends: channel, conversation_id and message_id (Solar composes the rest)."""
    body = _n8n_body(**over)
    if "message_id" in over:
        body.update(channel="telegram", conversation_id=body["chat_id"])
        body.pop("session_id", None)
        body.pop("request_id", None)
    return _http_json("POST", f"{base}/webhook/n8n", body, headers=_bearer())


def test_a_reply_decides_the_wait_answers_in_the_chat_and_never_reaches_the_router(bridge):
    mod, base, routed, solar_state, workspace = bridge
    made = _ask(solar_state, workspace)
    code, body = post(base, text="yes, go ahead", message_id="901", reply_to_message_id="900")
    assert code == 200 and body["status"] == "success", body
    assert body["decision"]["kind"] == "continuation_approved" and body["decision"]["task_id"] == made["task_id"]
    assert "approved" in body["reply_text"].lower()
    assert routed == []
    with solar_state.session() as store:
        view = store.continuation_view(made["task_id"])
        assert view["decision"] == dict(outcome="approve", comment="go ahead", via="gateway_telegram")
        assert view["comments"] == []
        assert view["state"] == "approved"
        assert store.task_status(made["task_id"]) == "draft"          # nothing queued
        receipt = store.continuation_receipt(made["task_id"], "telegram:456:901")["receipt"]
    assert receipt["via"] == "gateway_telegram" and receipt["comment"] == "go ahead"


def test_a_comment_keeps_the_wait_open(bridge):
    mod, base, routed, solar_state, workspace = bridge
    made = _ask(solar_state, workspace)
    code, body = post(base, text="what about Q3?", message_id="902")
    assert body["decision"]["kind"] == "continuation_comment" and routed == []
    with solar_state.session() as store:
        assert store.continuation_view(made["task_id"])["state"] == "waiting"


def test_a_message_with_nothing_waiting_goes_to_the_router_as_before(bridge):
    mod, base, routed, solar_state, workspace = bridge
    code, body = post(base, request_id="tg:12", text="yes")
    assert body["reply_text"] == "from the router" and len(routed) == 1


def test_a_chat_that_is_not_allowed_never_decides_anything(bridge):
    mod, base, routed, solar_state, workspace = bridge
    made = _ask(solar_state, workspace)
    code, body = post(base, request_id="tg:13", chat_id="999", session_id="telegram:999", text="yes")
    assert body["status"] == "failed" and body["error"] == "chat_not_allowed"
    with solar_state.session() as store:
        assert store.continuation_view(made["task_id"])["state"] == "waiting"


def test_a_wrong_secret_never_decides_anything(bridge):
    mod, base, routed, solar_state, workspace = bridge
    made = _ask(solar_state, workspace)
    code, body = _http_json("POST", f"{base}/webhook/n8n", _n8n_body(request_id="tg:14", text="yes"),
                            headers=_bearer("wrong-secret-value-xxxxxxxxxxxxxxxxxx"))
    assert code in (401, 403)
    with solar_state.session() as store:
        assert store.continuation_view(made["task_id"])["state"] == "waiting"


def test_the_exchange_joins_the_conversation_the_router_reads(bridge, tmp_path):
    mod, base, routed, solar_state, workspace = bridge
    _ask(solar_state, workspace)
    post(base, text="no, not yet", message_id="903")
    import conversation_log
    lines = conversation_log.conversation_file("telegram:456").read_text().splitlines()
    assert [__import__("json").loads(line)["role"] for line in lines] == ["user", "assistant"]


@pytest.mark.parametrize("failure", ["write", "lookup", "session", "log"])
def test_failed_reply_never_becomes_a_router_request(bridge, monkeypatch, failure):
    mod, base, routed, solar_state, workspace = bridge
    made = _ask(solar_state, workspace)
    import conversation_log

    def broken(*args, **kwargs):
        raise OSError("unavailable")

    with monkeypatch.context() as patch:
        if failure == "session":
            patch.setattr(solar_state, "session", broken)
        elif failure == "log":
            patch.setattr(conversation_log, "append", broken)
        else:
            method = "continuation_resolve" if failure == "write" else "continuation_open_questions"
            patch.setattr(solar_state.Session, method, broken)
        code, body = post(base, text="yes", message_id="981", reply_to_message_id="900")
    assert code == 200 and not routed
    assert body["decision"]["kind"] == ("continuation_approved" if failure == "log" else "continuation_unconfirmed")
    with solar_state.session() as store:
        assert store.task_status(made["task_id"]) == "draft"
        assert store.continuation_view(made["task_id"])["state"] == ("approved" if failure == "log" else "waiting")


@pytest.mark.parametrize("waiting,text,protected", [
    (False, "Show my calendar", False),
    (False, "yes, proceed", True),
    (True, "Check the numbers first", True),
])
def test_inbox_failure_only_protects_possible_answers(bridge, monkeypatch, waiting, text, protected):
    mod, base, routed, solar_state, workspace = bridge
    if waiting:
        _ask(solar_state, workspace)
    import continuation_inbox
    calls = []
    lookup = solar_state.Session.continuation_open_questions

    def counted(self, *args):
        calls.append(args)
        return lookup(self, *args)

    def fail(*args, **kwargs):
        raise OSError("inbox unavailable")

    monkeypatch.setattr(solar_state.Session, "continuation_open_questions", counted)
    monkeypatch.setattr(continuation_inbox, "handle", fail)
    code, body = post(base, text=text, message_id="982")
    assert code == 200 and calls == [("telegram", "456")]
    assert len(routed) == (0 if protected else 1)
    assert body["decision"]["kind"] == ("continuation_unconfirmed" if protected else "direct_reply")


@pytest.mark.parametrize("lang,prefix", [("en", "Could not confirm"), ("es", "No he podido confirmar")])
def test_unconfirmed_reply_uses_workspace_language_without_state(bridge, monkeypatch, lang, prefix):
    mod, base, routed, solar_state, workspace = bridge
    import continuation_inbox

    def unavailable(*args, **kwargs):
        raise OSError("state unavailable")

    monkeypatch.setattr(continuation_inbox, "settings_language", lambda path: lang)
    monkeypatch.setattr(solar_state, "session", unavailable)
    result = mod.answer_continuation("456", "983", "900", "comment")
    assert result["result"] == "unconfirmed" and result["reply_text"].startswith(prefix)
