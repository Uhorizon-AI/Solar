"""Issue #236: a long request must not make the bridge drop the next message, and a failure is said."""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from test_http_n8n_auth import _load_bridge
from test_websocket_n8n_cut import _load_ws

LONG = 5.0          # how long a blocked router waits before the test gives up on it


class FakeSocket:
    """One client connection that sends its messages and records the answers."""

    path = "/ws"

    def __init__(self, *payloads):
        self.payloads = [json.dumps(p) for p in payloads]
        self.sent = []

    async def __aiter__(self):
        for raw in self.payloads:
            yield raw

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def _request(rid, session="telegram:1"):
    return {"type": "request", "request_id": rid, "session_id": session, "user_id": "1",
            "text": rid, "channel": "telegram"}


def _ok(payload):
    return {"status": "success", "reply_text": f"re {payload['request_id']}",
            "decision": {"kind": "direct_reply"}}


def test_a_following_message_is_answered_while_a_long_one_runs(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    second_done = threading.Event()

    def router(payload):
        if payload["request_id"] == "long":
            assert second_done.wait(LONG), "the second message waited for the first one"
        return _ok(payload)

    monkeypatch.setattr(ws, "call_router", router)
    first, second = FakeSocket(_request("long", "telegram:1")), FakeSocket(_request("short", "telegram:2"))

    async def scenario():
        running = asyncio.create_task(ws.handle_connection(first))
        await asyncio.sleep(0.05)
        await ws.handle_connection(second)
        second_done.set()
        await running

    asyncio.run(scenario())
    assert second.sent[0]["reply_text"] == "re short"
    assert first.sent[0]["reply_text"] == "re long", first.sent


def test_two_messages_of_one_chat_run_in_order_and_the_loop_stays_free(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    events = []

    def router(payload):
        events.append(("start", payload["request_id"]))
        time.sleep(0.2)
        events.append(("end", payload["request_id"]))
        return _ok(payload)

    monkeypatch.setattr(ws, "call_router", router)
    one, two = FakeSocket(_request("one")), FakeSocket(_request("two"))
    ticks = []

    async def scenario():
        jobs = [asyncio.create_task(ws.handle_connection(one)), asyncio.create_task(ws.handle_connection(two))]
        while not all(job.done() for job in jobs):
            ticks.append(1)
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert events == [("start", "one"), ("end", "one"), ("start", "two"), ("end", "two")]
    assert one.sent[0]["reply_text"] == "re one" and two.sent[0]["reply_text"] == "re two"
    assert len(ticks) > 10, "the event loop was blocked"
    assert not ws._turns, "a finished chat leaves nothing behind"


def test_a_failed_request_is_answered_and_does_not_hold_the_next_one(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)

    def router(payload):
        if payload["request_id"] == "bad":
            raise RuntimeError("router broke")
        return _ok(payload)

    monkeypatch.setattr(ws, "call_router", router)
    socket = FakeSocket(_request("bad"), _request("good"))
    asyncio.run(ws.handle_connection(socket))
    assert [(r["request_id"], r["status"]) for r in socket.sent] == [("bad", "failed"), ("good", "success")]
    assert socket.sent[0]["error_code"] == "bridge_error"


@pytest.fixture
def telegram(monkeypatch, tmp_path):
    bridge = _load_bridge(monkeypatch, tmp_path=tmp_path)
    sent = []
    monkeypatch.setattr(bridge, "send_telegram", lambda chat, text: sent.append((chat, text)))
    return bridge, sent


@pytest.mark.parametrize("error", [TimeoutError("timed out during opening handshake"), ConnectionError("refused")])
def test_a_message_that_could_not_be_processed_is_reported_to_the_chat(telegram, monkeypatch, error):
    bridge, sent = telegram

    async def fail(_payload):
        raise error

    monkeypatch.setattr(bridge, "request_solar", fail)
    bridge.WebhookHandler.process_telegram_async("k", _request("x"), "456")
    assert sent == [("456", bridge.TELEGRAM_FAILURE_REPLY)]
    assert str(error) not in sent[0][1]


def test_a_reply_telegram_refuses_is_reported_too(telegram, monkeypatch):
    bridge, sent = telegram

    async def answer(_payload):
        return {"reply_text": "*broken markdown", "decision": {"kind": "direct_reply"}}

    def send(chat, text):
        if text.startswith("*"):
            raise OSError("HTTP Error 400: Bad Request")
        sent.append((chat, text))

    monkeypatch.setattr(bridge, "request_solar", answer)
    monkeypatch.setattr(bridge, "send_telegram", send)
    bridge.WebhookHandler.process_telegram_async("k", _request("x"), "456")
    assert sent == [("456", bridge.TELEGRAM_FAILURE_REPLY)]


def test_a_failure_that_cannot_be_reported_does_not_escape(telegram, monkeypatch):
    bridge, _ = telegram

    async def fail(_payload):
        raise ConnectionError("refused")

    def offline(*_args):
        raise OSError("no network")

    monkeypatch.setattr(bridge, "request_solar", fail)
    monkeypatch.setattr(bridge, "send_telegram", offline)
    bridge._inflight_updates.add("k")
    bridge.WebhookHandler.process_telegram_async("k", _request("x"), "456")
    assert "k" not in bridge._inflight_updates and "k" not in bridge._processed_updates
