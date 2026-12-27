"""Issue #236: a long request must not make the bridge drop the next message, and a failure is said."""
from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from test_http_n8n_auth import SECRET, _bearer, _http_json, _load_bridge, _n8n_body, _start_server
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

    def router(payload, _deadline=None):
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

    def router(payload, _deadline=None):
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

    def router(payload, _deadline=None):
        if payload["request_id"] == "bad":
            time.sleep(0.2)                  # the other one is already waiting for its turn
            raise RuntimeError("router broke")
        return _ok(payload)

    monkeypatch.setattr(ws, "call_router", router)
    bad, good = FakeSocket(_request("bad")), FakeSocket(_request("good"))

    async def scenario():
        await asyncio.wait_for(asyncio.gather(ws.handle_connection(bad), ws.handle_connection(good)), LONG)

    asyncio.run(scenario())
    assert (bad.sent[0]["status"], bad.sent[0]["error_code"]) == ("failed", "bridge_error")
    assert good.sent[0]["status"] == "success"


def test_an_n8n_request_waits_for_its_turn_within_its_own_budget(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    monkeypatch.setattr(ws, "n8n_sync_timeout_sec", lambda: 0.3)
    started = []

    def router(payload, deadline=None):
        started.append((payload["request_id"], deadline))
        time.sleep(0.8)
        return _ok(payload)

    monkeypatch.setattr(ws, "call_router", router)
    late = dict(_request("late"), channel="n8n")

    async def scenario():
        first = asyncio.create_task(ws.route(_request("first")))
        await asyncio.sleep(0.05)
        begun = time.monotonic()
        answer = await ws.route(late)
        waited = time.monotonic() - begun
        await first
        return answer, waited

    answer, waited = asyncio.run(scenario())
    assert answer["error_code"] == "n8n_sync_timeout" and answer["reply_text"] == ws.N8N_SYNC_TIMEOUT_REPLY
    assert waited < 0.7
    assert started == [("first", None)], "an expired turn must never start"


def test_the_router_gets_only_the_time_left(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    monkeypatch.setattr(ws.subprocess, "Popen", lambda *_a, **_k: pytest.fail("the router started"))
    answer = ws.call_router(dict(_request("x"), channel="n8n"), time.monotonic() - 1)
    assert answer["error_code"] == "n8n_sync_timeout"


def test_a_turn_belongs_to_the_summary_file_the_router_writes(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    key = lambda session, user="1": ws._turn_key({"session_id": session, "user_id": user})
    assert key("custom:a_b") == key("custom:a:b"), "both write the same summary"
    assert key(None) == key("None"), "the router reads both as the same name"
    assert key("telegram:1") != key("telegram:2")
    assert key("", "ana") != key("", "luis"), "without a session each person has their own turn"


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
    assert sent == [("456", bridge.FAILURE_REPLY)]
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
    assert sent == [("456", bridge.UNDELIVERED_REPLY)]
    assert "again" not in sent[0][1], "the request was handled: a retry could repeat its effects"


def test_n8n_gets_a_text_to_send_when_the_request_fails(monkeypatch, tmp_path):
    bridge = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    outcomes = [ConnectionError("refused"), {"status": "failed", "reply_text": "", "error": "no provider"},
                {"status": "success", "reply_text": "never reached"}]

    async def solar(_payload):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(bridge, "request_solar", solar)
    server, base = _start_server(bridge)
    try:
        # The same request id each time: a lost connection may be retried, a router failure is an answer.
        answers = [_http_json("POST", f"{base}/webhook/n8n", _n8n_body(), _bearer()) for _ in range(3)]
    finally:
        server.shutdown()
    for status, body in answers:
        assert (status, body["status"], body["reply_text"]) == (200, "failed", bridge.FAILURE_REPLY), body
    assert len(outcomes) == 1


def test_a_failure_that_cannot_be_reported_does_not_escape(telegram, monkeypatch):
    bridge, _ = telegram

    async def fail(_payload):
        raise ConnectionError("refused")

    tried = []

    def offline(*args):
        tried.append(args)
        raise OSError("no network")

    monkeypatch.setattr(bridge, "request_solar", fail)
    monkeypatch.setattr(bridge, "send_telegram", offline)
    bridge._inflight_updates.add("k")
    bridge.WebhookHandler.process_telegram_async("k", _request("x"), "456")
    assert tried == [("456", bridge.FAILURE_REPLY)]
    assert "k" not in bridge._inflight_updates and "k" not in bridge._processed_updates


def test_technical_detail_never_reaches_the_chat(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    answer = ws._parse_router_stdout("", "Traceback: /private/path", _request("x"))
    assert (answer["reply_text"], answer["error"]) == (ws.UNFINISHED_REPLY, "Traceback: /private/path")

    def router(*_args):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(ws, "call_router", router)
    socket = FakeSocket(_request("x"))
    asyncio.run(ws.handle_connection(socket))
    assert (socket.sent[0]["reply_text"], socket.sent[0]["error"]) == (ws.UNFINISHED_REPLY, "secret detail")


def test_the_router_does_not_start_with_too_little_time_left(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    monkeypatch.setattr(ws, "n8n_sync_timeout_sec", lambda: 90)
    monkeypatch.setattr(ws.subprocess, "Popen", lambda *_a, **_k: pytest.fail("the router started"))
    answer = ws.call_router(dict(_request("x"), channel="n8n"), time.monotonic() + ws.N8N_MIN_START_SEC - 1)
    assert (answer["error_code"], answer["not_started"]) == ("n8n_sync_timeout", True)


def test_n8n_may_repeat_a_request_that_never_started(monkeypatch, tmp_path):
    bridge = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    outcomes = [{"status": "failed", "reply_text": "late", "not_started": True},
                {"status": "success", "reply_text": "done"}]

    async def solar(_payload):
        return outcomes.pop(0)

    monkeypatch.setattr(bridge, "request_solar", solar)
    server, base = _start_server(bridge)
    try:
        texts = [_http_json("POST", f"{base}/webhook/n8n", _n8n_body(), _bearer())[1]["reply_text"] for _ in range(3)]
    finally:
        server.shutdown()
    assert texts == ["late", "done", "done"]


def test_n8n_gets_a_text_when_the_state_cannot_be_read(monkeypatch, tmp_path):
    bridge = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)

    def unreadable(_rid):
        raise OSError(5, "I/O error")

    async def solar(_payload):
        pytest.fail("it may already have a task")

    monkeypatch.setattr(bridge, "find_task_for_origin_request", unreadable)
    monkeypatch.setattr(bridge, "request_solar", solar)
    server, base = _start_server(bridge)
    try:
        status, body = _http_json("POST", f"{base}/webhook/n8n", _n8n_body(), _bearer())
    finally:
        server.shutdown()
    assert (status, body["status"], body["reply_text"], body["error"]) == (
        200, "failed", bridge.FAILURE_REPLY, "state_unavailable")


def test_a_router_failure_without_text_still_answers_the_chat(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    answer = ws._parse_router_stdout('{"status": "failed", "reply_text": "", "error": "no provider"}', "", _request("x"))
    assert (answer["reply_text"], answer["error"]) == (ws.UNFINISHED_REPLY, "no provider")


def test_a_router_that_cannot_be_launched_did_not_start(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    monkeypatch.setattr(ws, "AI_ROUTER_PYTHON", str(tmp_path / "missing-python"))
    answer = ws.call_router(dict(_request("x"), channel="n8n"))
    assert (answer["status"], answer["not_started"], answer["reply_text"]) == ("failed", True, ws.FAILURE_REPLY)


class LosesTheAnswer:
    """A connection that takes the request and then breaks."""

    received = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def send(self, _raw):
        type(self).received += 1

    async def recv(self):
        raise ConnectionResetError("gone")


def test_a_request_whose_answer_was_lost_is_not_run_again(monkeypatch, tmp_path):
    bridge = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    monkeypatch.setattr(LosesTheAnswer, "received", 0)
    monkeypatch.setattr(bridge, "connect", lambda *_a, **_k: LosesTheAnswer())
    server, base = _start_server(bridge)
    try:
        bodies = [_http_json("POST", f"{base}/webhook/n8n", _n8n_body(), _bearer())[1] for _ in range(2)]
    finally:
        server.shutdown()
    assert [b["reply_text"] for b in bodies] == [bridge.LOST_REPLY] * 2
    assert LosesTheAnswer.received == 1


def test_telegram_is_told_that_the_answer_was_lost(telegram, monkeypatch):
    bridge, sent = telegram
    monkeypatch.setattr(bridge, "connect", lambda *_a, **_k: LosesTheAnswer())
    bridge.WebhookHandler.process_telegram_async("k", _request("x"), "456")
    assert sent == [("456", bridge.LOST_REPLY)]
    assert not bridge.reserve_telegram_update("k"), "the same update is not run again"


def _wait_until(condition):
    end = time.monotonic() + LONG
    while not condition():
        assert time.monotonic() < end, "it never happened"
        time.sleep(0.01)


def test_messages_of_one_chat_reach_the_router_in_order_of_arrival(telegram, monkeypatch):
    bridge, _ = telegram
    first_may_end, seen = threading.Event(), []

    async def solar(payload):
        rid = payload["request_id"]
        if rid == "one":
            # Slow to connect: without an order of its own, "two" would get there before it.
            await asyncio.to_thread(first_may_end.wait, LONG)
        seen.append(rid)
        return _ok(payload)

    monkeypatch.setattr(bridge, "request_solar", solar)
    bridge.start_telegram_message("k1", _request("one"), "456")
    bridge.start_telegram_message("k2", _request("two"), "456")
    bridge.start_telegram_message("k3", _request("other"), "789")
    _wait_until(lambda: seen == ["other"])       # another chat does not wait
    time.sleep(0.1)
    assert seen == ["other"]
    first_may_end.set()
    _wait_until(lambda: not bridge._pending_messages)
    assert seen == ["other", "one", "two"]
    assert not bridge._last_of_chat, "a finished chat leaves nothing behind"


def test_a_message_that_gets_no_thread_can_be_sent_again(telegram, monkeypatch):
    bridge, _ = telegram

    def no_thread(_self):
        raise RuntimeError("can't start new thread")

    assert bridge.reserve_telegram_update("k")
    monkeypatch.setattr(bridge.threading.Thread, "start", no_thread)
    with pytest.raises(RuntimeError):
        bridge.start_telegram_message("k", _request("x"), "456")
    assert not bridge._pending_messages and not bridge._last_of_chat
    assert bridge.reserve_telegram_update("k")


def test_the_webhook_keeps_the_order_of_a_chat(monkeypatch, tmp_path):
    bridge = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    monkeypatch.setattr(bridge, "TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(bridge, "send_telegram", lambda *_a: None)
    first_may_end, seen = threading.Event(), []

    async def solar(payload):
        if payload["text"] == "one":
            await asyncio.to_thread(first_may_end.wait, LONG)
        seen.append(payload["text"])
        return _ok(payload)

    monkeypatch.setattr(bridge, "request_solar", solar)
    server, base = _start_server(bridge)
    headers = {"X-Telegram-Bot-Api-Secret-Token": bridge.telegram_webhook_secret.derive("test-token")}
    try:
        for number, text in enumerate(("one", "two"), 1):
            update = {"update_id": number, "message": {"message_id": number, "chat": {"id": 456},
                                                       "from": {"id": 1}, "text": text}}
            status, body = _http_json("POST", f"{base}/webhook/telegram", update, headers)
            assert (status, body.get("accepted")) == (200, True)
        time.sleep(0.2)
        assert seen == []
        first_may_end.set()
        _wait_until(lambda: len(seen) == 2)
    finally:
        first_may_end.set()
        server.shutdown()
    assert seen == ["one", "two"]


def test_a_failed_start_does_not_let_the_next_one_overtake_the_running_one(telegram, monkeypatch):
    bridge, _ = telegram
    first_runs, first_may_end, seen = threading.Event(), threading.Event(), []

    def hold():
        first_runs.set()
        first_may_end.wait(LONG)

    async def solar(payload):
        if payload["request_id"] == "one":
            await asyncio.to_thread(hold)
        seen.append(payload["request_id"])
        return _ok(payload)

    monkeypatch.setattr(bridge, "request_solar", solar)
    bridge.start_telegram_message("k1", _request("one"), "456")
    assert first_runs.wait(LONG)                 # it needs no more threads
    with monkeypatch.context() as full:
        full.setattr(threading.Thread, "start", lambda _self: (_ for _ in ()).throw(RuntimeError("no thread")))
        with pytest.raises(RuntimeError):
            bridge.start_telegram_message("k2", _request("two"), "456")
    bridge.start_telegram_message("k3", _request("three"), "456")
    time.sleep(0.2)
    assert seen == []
    first_may_end.set()
    _wait_until(lambda: not bridge._pending_messages)
    assert seen == ["one", "three"] and not bridge._last_of_chat


def test_a_stop_adds_no_notice_to_an_answer_on_its_way_and_starts_nothing(telegram, monkeypatch):
    bridge, _ = telegram
    sent, ran = [], []

    async def solar(payload):
        ran.append(payload["request_id"])
        return _ok(payload)

    def slow(chat, text):
        if text.startswith("re "):
            time.sleep(0.4)
        sent.append(text)

    monkeypatch.setattr(bridge, "request_solar", solar)
    monkeypatch.setattr(bridge, "send_telegram", slow)
    bridge.start_telegram_message("k1", _request("one"), "456")
    bridge.start_telegram_message("k2", _request("two"), "456")
    _wait_until(lambda: ran == ["one"])
    _wait_until(lambda: bridge._pending_messages["k1"]["answering"])
    bridge.report_pending_messages(grace=0)
    assert sorted(sent) == sorted(["re one", bridge.FAILURE_REPLY])
    _wait_until(lambda: not bridge._pending_messages)
    assert ran == ["one"], "the chat was told to send the other one again"
    assert bridge.reserve_telegram_update("k3")
    with pytest.raises(RuntimeError):
        bridge.start_telegram_message("k3", _request("late"), "456")
    assert bridge.reserve_telegram_update("k3"), "Telegram may send it to the next bridge"


def test_a_waiting_message_does_not_start_during_the_grace_and_is_reported(telegram, monkeypatch):
    bridge, sent = telegram
    ran = []

    async def solar(payload):
        ran.append(payload["request_id"])
        await asyncio.sleep(0.2)                 # it ends within the grace: the next one could start
        return _ok(payload)

    monkeypatch.setattr(bridge, "request_solar", solar)
    bridge.start_telegram_message("k1", _request("one"), "456")
    bridge.start_telegram_message("k2", _request("two"), "456")
    _wait_until(lambda: ran == ["one"])
    bridge.report_pending_messages()
    _wait_until(lambda: not bridge._pending_messages)
    assert ran == ["one"]
    assert sorted(sent) == sorted([("456", "re one"), ("456", bridge.FAILURE_REPLY)])


def test_a_stop_waits_a_moment_for_a_message_about_to_end(telegram, monkeypatch):
    bridge, sent = telegram

    async def solar(payload):
        await asyncio.sleep(0.2)
        return _ok(payload)

    monkeypatch.setattr(bridge, "request_solar", solar)
    bridge.start_telegram_message("k", _request("x"), "456")
    _wait_until(lambda: bridge._pending_messages["k"]["started"])
    bridge.report_pending_messages()
    assert sent == [("456", "re x")]


STOPPED_BRIDGE = """
import asyncio, pathlib, sys, types
sys.path.insert(0, sys.argv[1])
try:
    from websockets.client import connect
except ImportError:                  # CI has no websockets: nothing here connects
    client = types.ModuleType("websockets.client")
    client.connect = None
    sys.modules.update({"websockets": types.ModuleType("websockets"), "websockets.client": client})
import run_http_webhook_bridge as bridge
out = pathlib.Path(sys.argv[2])

async def never(_payload):
    await asyncio.sleep(60)

def send(chat, text):
    with out.open("a") as f:
        f.write(f"{chat}|{text}\\n")

bridge.request_solar, bridge.send_telegram = never, send
request = {"request_id": "x"}
bridge.start_telegram_message("k1", request, "456")
bridge.start_telegram_message("k2", request, "456")
bridge.start_telegram_message("k3", request, "456")
real = bridge.BridgeServer.serve_forever

def serve(self):
    print("ready", flush=True)
    real(self)

bridge.BridgeServer.serve_forever = serve
bridge.main()
"""


def test_a_stopped_bridge_tells_the_chat_before_it_ends(telegram, tmp_path):
    bridge, _ = telegram
    out = tmp_path / "sent"
    scripts = str(pathlib.Path(bridge.__file__).parent)
    proc = subprocess.Popen([sys.executable, "-u", "-c", STOPPED_BRIDGE, scripts, str(out)],
                            stdout=subprocess.PIPE, text=True)
    try:
        for line in proc.stdout:
            if line.strip() == "ready":
                break
        else:
            pytest.fail(f"the bridge ended before it was ready (exit {proc.wait(LONG)})")
        time.sleep(0.2)
        begun = time.monotonic()
        proc.terminate()
        assert proc.wait(LONG) == 0
        took = time.monotonic() - begun
    finally:
        proc.kill()
        proc.stdout.close()
    assert sorted(out.read_text().splitlines()) == sorted(
        [f"456|{bridge.LOST_REPLY}", f"456|{bridge.FAILURE_REPLY}"]), "one for the running one, one for the rest"
    assert took < 2, "stop_transport_gateway.sh kills it after 2 s"


def test_an_answer_that_cannot_be_stored_is_not_worked_out_twice(monkeypatch, tmp_path):
    bridge = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    calls = []

    async def solar(_payload):
        calls.append(1)
        return {"status": "success", "reply_text": "done"}

    monkeypatch.setattr(bridge, "request_solar", solar)
    server, base = _start_server(bridge)
    ledger = bridge.n8n_ledger_dir()
    write = pathlib.Path.write_text

    def full(self, *args, **kwargs):
        if self.parent == ledger:
            raise OSError(28, "No space left on device")
        return write(self, *args, **kwargs)

    try:
        with monkeypatch.context() as disk:
            disk.setattr(pathlib.Path, "write_text", full)
            texts = [_http_json("POST", f"{base}/webhook/n8n", _n8n_body(), _bearer())[1]["reply_text"]
                     for _ in range(2)]
        assert (texts, len(calls)) == (["done", "done"], 1)
        bridge.n8n_ledger_save("later", 200, {})
        assert "later" not in bridge._n8n_unsaved, "a stored answer is not kept in memory"
    finally:
        server.shutdown()


def test_what_never_ran_may_be_sent_again(monkeypatch, tmp_path):
    ws = _load_ws(monkeypatch, tmp_path)
    invalid = FakeSocket({"type": "request", "request_id": "x"})
    asyncio.run(ws.handle_connection(invalid))
    assert (invalid.sent[0]["error_code"], invalid.sent[0]["reply_text"]) == ("bridge_error", ws.FAILURE_REPLY)
    assert invalid.sent[0]["not_started"], "n8n may send it again once corrected"

    monkeypatch.setattr(ws, "_ROUTER_SCRIPT", tmp_path / "run_router.py")
    for channel in ("n8n", "telegram"):
        answer = ws.call_router(dict(_request("x"), channel=channel))
        assert (answer["not_started"], answer["reply_text"]) == (True, ws.FAILURE_REPLY)
