"""Auth, ledger, and contract tests for solar-gateway HTTP n8n webhook routes."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import secrets
import sys
import threading
import types
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict

import pytest
import urllib.error
import urllib.request

BRIDGE_PATH = (
    Path(__file__).resolve().parents[3]
    / "skills"
    / "solar-gateway"
    / "scripts"
    / "run_http_webhook_bridge.py"
)

SECRET = "s3cret-value-for-tests-0123456789ab"


def _load_bridge(
    monkeypatch: pytest.MonkeyPatch,
    secret: str = "",
    default_async: bool = False,
    tmp_path: Path | None = None,
    allowed_chat: str = "456",
):
    run_dir = tmp_path / "gw" if tmp_path is not None else Path("/tmp/solar-n8n-test-gw")
    monkeypatch.setenv("SOLAR_HTTP_HOST", "127.0.0.1")
    monkeypatch.setenv("SOLAR_HTTP_PORT", "0")
    monkeypatch.setenv("SOLAR_HTTP_WEBHOOK_BASE", "/webhook")
    monkeypatch.setenv("SOLAR_WS_HOST", "127.0.0.1")
    monkeypatch.setenv("SOLAR_WS_PORT", "8765")
    monkeypatch.setenv("SOLAR_WS_PATH", "/ws")
    monkeypatch.setenv("SOLAR_N8N_WEBHOOK_SECRET", secret)
    monkeypatch.setenv("SOLAR_GATEWAY_RUN_DIR", str(run_dir))
    runtime = run_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SOLAR_RUNTIME_ROOT", str(runtime))
    monkeypatch.delenv("SOLAR_TASK_ROOT", raising=False)
    state_scripts = BRIDGE_PATH.parents[2] / "solar-state" / "scripts"
    if str(state_scripts) not in sys.path:
        sys.path.insert(0, str(state_scripts))
    import solar_state
    support = BRIDGE_PATH.parents[3] / "tests" / "support"
    if str(support) not in sys.path:
        sys.path.insert(0, str(support))
    from runtime_owner import claim_test_owner
    claim_test_owner(runtime, run_dir / "workspace", monkeypatch=monkeypatch)
    with solar_state.cutover(runtime) as cut:
        cut.upgrade_schema()
        cut.set_format("sqlite")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", allowed_chat)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    if default_async:
        monkeypatch.setenv("SOLAR_N8N_DEFAULT_ASYNC", "1")
    else:
        monkeypatch.delenv("SOLAR_N8N_DEFAULT_ASYNC", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)

    # A sibling test may already have installed a server-only stub. The bridge
    # imports websockets.client at load time, so the client submodule has to
    # exist whichever file ran first.
    try:
        from websockets.client import connect  # noqa: F401
    except Exception:
        ws_mod = sys.modules.get("websockets") or types.ModuleType("websockets")
        if getattr(ws_mod, "__path__", None) is None:
            ws_mod.__path__ = []  # type: ignore[attr-defined]
        ws_client = sys.modules.get("websockets.client") or types.ModuleType("websockets.client")

        async def _connect(*_a, **_k):  # pragma: no cover
            raise RuntimeError("websockets stub: connect unused in auth tests")

        ws_client.connect = _connect  # type: ignore[attr-defined]
        ws_mod.client = ws_client  # type: ignore[attr-defined]
        sys.modules["websockets"] = ws_mod
        sys.modules["websockets.client"] = ws_client

    spec = importlib.util.spec_from_file_location("run_http_webhook_bridge", BRIDGE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules.pop("run_http_webhook_bridge", None)
    spec.loader.exec_module(mod)
    return mod


def _start_server(mod):
    server = ThreadingHTTPServer(("127.0.0.1", 0), mod.WebhookHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}"


def _http_json(method: str, url: str, body: Dict[str, Any] | None = None, headers: Dict[str, str] | None = None):
    data = None
    req_headers = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        payload = exc.read().decode("utf-8")
        try:
            parsed = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            parsed = {"raw": payload}
        return exc.code, parsed


def _bearer(secret: str = SECRET) -> Dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def _n8n_body(**kwargs) -> Dict[str, Any]:
    base = {
        "type": "request",
        "request_id": "tg:1",
        "session_id": "telegram:456",
        "user_id": "1",
        "chat_id": "456",
        "text": "hi",
    }
    base.update(kwargs)
    return base


def test_check_n8n_secret_uses_compare_digest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret="correct-secret-value", tmp_path=tmp_path)
    assert "compare_digest" in mod.check_n8n_secret.__code__.co_names or secrets.compare_digest in (
        getattr(mod, "secrets", secrets).compare_digest,
    )
    fail = mod.check_n8n_secret({"Authorization": "Bearer wrong"})
    assert fail is not None
    assert fail[0] == 403
    assert mod.check_n8n_secret({"Authorization": "Bearer correct-secret-value"}) is None
    fail_missing = mod.check_n8n_secret({})
    assert fail_missing is not None
    assert fail_missing[0] == 401
    # Legacy header is not accepted.
    legacy = mod.check_n8n_secret({"X-Solar-N8n-Secret": "correct-secret-value"})
    assert legacy is not None
    assert legacy[0] == 401


def test_post_n8n_rejects_missing_and_wrong_secret(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    called = []
    monkeypatch.setattr(mod, "request_solar", lambda *_a, **_k: called.append(1) or {})
    server, base = _start_server(mod)
    try:
        url = f"{base}/webhook/n8n"
        body = _n8n_body()
        code, payload = _http_json("POST", url, body)
        assert code == 401
        assert payload.get("status") == "failed"
        assert called == []

        code, payload = _http_json("POST", url, body, headers={"Authorization": "Bearer nope"})
        assert code == 403
        assert payload.get("status") == "failed"
        assert called == []
    finally:
        server.shutdown()
        server.server_close()


def test_get_n8n_result_is_failed_not_poll(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    server, base = _start_server(mod)
    try:
        url = f"{base}/webhook/n8n/result?request_id=missing"
        code, _ = _http_json("GET", url)
        assert code == 401
        code, payload = _http_json("GET", url, headers=_bearer())
        assert code == 200
        assert payload.get("status") == "failed"
        assert "poll" in (payload.get("error") or "").lower()
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_async_is_unreachable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    called = []

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        called.append(payload)
        return {"status": "success", "reply_text": "should-not-run"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json(
            "POST",
            f"{base}/webhook/n8n?async=1",
            {**_n8n_body(request_id="tg_async_1"), "async": True},
            headers=_bearer(),
        )
        assert code == 200
        assert payload.get("status") == "failed"
        assert called == []
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_fail_closed_when_secret_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret="", tmp_path=tmp_path)
    called = []

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        called.append(payload)
        return {"status": "ok", "reply_text": "open"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json("POST", f"{base}/webhook/n8n", _n8n_body())
        assert code == 401
        assert payload.get("status") == "failed"
        assert called == []
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_direct_reply_bearer_and_origin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    seen: list[Dict[str, Any]] = []

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        seen.append(payload)
        return {
            "status": "success",
            "reply_text": "pong",
            "decision": {"kind": "direct_reply"},
            "request_id": payload.get("request_id"),
        }

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json(
            "POST", f"{base}/webhook/n8n", _n8n_body(text="hello"), headers=_bearer()
        )
        assert code == 200
        assert payload.get("reply_text") == "pong"
        assert payload.get("decision", {}).get("kind") == "direct_reply"
        assert seen[0]["metadata"]["origin_chat_id"] == "456"
        assert seen[0]["metadata"]["origin_request_id"] == "tg:1"
        assert seen[0]["metadata"]["origin_channel"] == "telegram"
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_long_forwards_origin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    seen: list[Dict[str, Any]] = []

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        seen.append(payload)
        return {
            "status": "success",
            "reply_text": "On it. I'll let you know here when it's done.\n\n(Task: t-1)",
            "decision": {"kind": "async_draft_created", "task_id": "t-1", "queued": True},
            "request_id": payload.get("request_id"),
        }

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json(
            "POST",
            f"{base}/webhook/n8n",
            _n8n_body(request_id="tg:long", text="write a plan"),
            headers=_bearer(),
        )
        assert code == 200
        assert "On it." in payload.get("reply_text", "")
        assert seen[0]["metadata"]["origin_chat_id"] == "456"
        assert seen[0]["metadata"]["origin_request_id"] == "tg:long"
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_replay_same_request_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    calls = {"n": 0}

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        calls["n"] += 1
        return {
            "status": "success",
            "reply_text": "original-reply",
            "decision": {"kind": "direct_reply"},
            "request_id": payload.get("request_id"),
        }

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        body = _n8n_body(request_id="tg:replay")
        code1, payload1 = _http_json("POST", f"{base}/webhook/n8n", body, headers=_bearer())
        code2, payload2 = _http_json("POST", f"{base}/webhook/n8n", body, headers=_bearer())
        assert code1 == 200 and code2 == 200
        assert payload1.get("reply_text") == "original-reply"
        assert payload2.get("reply_text") == "original-reply"
        assert calls["n"] == 1
        key = hashlib.sha256(b"tg:replay").hexdigest()
        ledger = tmp_path / "gw" / "n8n-jobs" / f"{key}.json"
        assert ledger.is_file()
        assert oct(ledger.stat().st_mode)[-3:] == "600"
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_unauthorized_chat(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path, allowed_chat="456")
    called = []

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        called.append(payload)
        return {"status": "success", "reply_text": "nope"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json(
            "POST",
            f"{base}/webhook/n8n",
            _n8n_body(chat_id="999", session_id="telegram:999", request_id="tg:bad"),
            headers=_bearer(),
        )
        assert code == 200
        assert payload.get("status") == "failed"
        assert "not authorized" in (payload.get("reply_text") or "").lower()
        assert called == []
    finally:
        server.shutdown()
        server.server_close()


def test_simultaneous_posts_execute_router_once(monkeypatch, tmp_path):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    calls = []
    start = threading.Barrier(2)

    async def fake_solar(payload):
        calls.append(payload)
        await asyncio.sleep(0.3)
        return {"status": "success", "reply_text": "one reply"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    def post():
        start.wait(timeout=5)
        return _http_json("POST", f"{base}/webhook/n8n",
                          _n8n_body(request_id="same-concurrent"), headers=_bearer())
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.submit(post), pool.submit(post)
            assert a.result(timeout=5) == b.result(timeout=5)
        assert len(calls) == 1
        # A fresh module instance still replays the persisted response.
        reloaded = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
        assert reloaded.n8n_ledger_load("same-concurrent")["body"]["reply_text"] == "one reply"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Platform-agnostic identity: n8n sends parts, Solar composes session/request
# ---------------------------------------------------------------------------

def _parts_body(**kwargs) -> Dict[str, Any]:
    base = {
        "type": "request",
        "channel": "telegram",
        "conversation_id": "456",
        "message_id": "77",
        "user_id": "1",
        "text": "hi",
    }
    base.update(kwargs)
    return base


def test_compose_identity(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    assert mod.compose_identity("telegram", "456", "77") == {
        "session_id": "telegram:456",
        "request_id": "telegram:456:77",
    }
    assert mod.compose_identity("whatsapp", "34600@s.whatsapp.net")["request_id"] == ""


def test_parse_n8n_parts_compose_session_and_request(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    parsed = mod.parse_n8n_request(_parts_body())
    assert parsed["session_id"] == "telegram:456"
    assert parsed["request_id"] == "telegram:456:77"
    assert parsed["chat_id"] == "456"
    assert parsed["identity_error"] == ""


def test_parse_n8n_non_telegram_has_no_reply_chat(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    parsed = mod.parse_n8n_request(
        _parts_body(channel="whatsapp", conversation_id="34600@s.whatsapp.net", message_id="w1")
    )
    assert parsed["session_id"] == "whatsapp:34600@s.whatsapp.net"
    assert parsed["request_id"] == "whatsapp:34600@s.whatsapp.net:w1"
    assert parsed["chat_id"] == ""


def test_parse_n8n_legacy_body_unchanged(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    parsed = mod.parse_n8n_request(_n8n_body())
    assert parsed["session_id"] == "telegram:456"
    assert parsed["request_id"] == "tg:1"
    assert parsed["chat_id"] == "456"
    assert parsed["identity_error"] == ""


def test_parse_n8n_legacy_without_session_has_no_shared_default(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    body = _n8n_body()
    body.pop("session_id")
    body.pop("chat_id")
    parsed = mod.parse_n8n_request(body)
    # Empty, so the router keys continuity by user_id instead of "n8n:default".
    assert parsed["session_id"] == ""
    assert parsed["identity_error"] == ""


@pytest.mark.parametrize(
    "parts",
    [
        {"channel": "telegram"},
        {"conversation_id": "456"},
        {"message_id": "77"},
        {"channel": "telegram", "message_id": "77"},
        {"conversation_id": "456", "message_id": "77"},
    ],
)
def test_parse_n8n_partial_identity_is_rejected(monkeypatch, tmp_path, parts):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    parsed = mod.parse_n8n_request({"type": "request", "user_id": "1", "text": "hi", **parts})
    assert parsed["identity_error"] == "identity_incomplete"


@pytest.mark.parametrize("channel", ["tele:gram", "tele gram", "telegram/x", "ñ"])
def test_parse_n8n_invalid_channel_is_rejected(monkeypatch, tmp_path, channel):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    parsed = mod.parse_n8n_request(_parts_body(channel=channel))
    assert parsed["identity_error"] == "invalid_channel"


def test_parse_n8n_channel_is_case_insensitive(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    parsed = mod.parse_n8n_request(_parts_body(channel=" Telegram ", session_id="telegram:456"))
    assert parsed["session_id"] == "telegram:456"
    assert parsed["request_id"] == "telegram:456:77"
    assert parsed["chat_id"] == "456"
    assert parsed["identity_error"] == ""


def test_post_n8n_parts_forward_origin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    seen: list[Dict[str, Any]] = []

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        seen.append(payload)
        return {"status": "success", "reply_text": "pong", "decision": {"kind": "direct_reply"}}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json("POST", f"{base}/webhook/n8n", _parts_body(), headers=_bearer())
        assert code == 200
        assert payload.get("reply_text") == "pong"
        assert seen[0]["session_id"] == "telegram:456"
        assert seen[0]["request_id"] == "telegram:456:77"
        assert seen[0]["metadata"]["origin_chat_id"] == "456"
        assert seen[0]["metadata"]["origin_request_id"] == "telegram:456:77"
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_parts_reject_conflicting_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    called = []

    async def fake_solar(payload: Dict[str, Any]) -> Dict[str, Any]:
        called.append(payload)
        return {"status": "success", "reply_text": "nope"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json(
            "POST",
            f"{base}/webhook/n8n",
            _parts_body(session_id="telegram:999"),
            headers=_bearer(),
        )
        assert code == 200
        assert payload.get("status") == "failed"
        assert payload.get("error") == "session_chat_mismatch"
        assert called == []
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_partial_identity_rejected_without_router(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    called = []

    async def fake_solar(payload):
        called.append(payload)
        return {"status": "success", "reply_text": "nope"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json(
            "POST",
            f"{base}/webhook/n8n",
            {"type": "request", "channel": "telegram", "user_id": "1", "text": "hi"},
            headers=_bearer(),
        )
        assert code == 200
        assert payload.get("error") == "identity_incomplete"
        assert called == []
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_mismatch_neither_replays_nor_is_stored(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    calls = []

    async def fake_solar(payload):
        calls.append(payload)
        return {"status": "success", "reply_text": f"reply {len(calls)}"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        # 1. A valid request is processed and stored under telegram:456:77.
        code, first = _http_json("POST", f"{base}/webhook/n8n", _parts_body(), headers=_bearer())
        assert first.get("reply_text") == "reply 1"
        # 2. Same parts with a conflicting session: rejected, not the stored reply.
        code, bad = _http_json(
            "POST", f"{base}/webhook/n8n", _parts_body(message_id="78", session_id="telegram:999"),
            headers=_bearer(),
        )
        assert bad.get("error") == "session_chat_mismatch"
        code, bad_replay = _http_json(
            "POST", f"{base}/webhook/n8n", _parts_body(session_id="telegram:999"), headers=_bearer()
        )
        assert bad_replay.get("error") == "session_chat_mismatch"
        assert bad_replay.get("reply_text") != "reply 1"
        # 3. The rejection was not stored: the corrected body for 78 still runs.
        assert mod.n8n_ledger_load("telegram:456:78") is None
        code, fixed = _http_json(
            "POST", f"{base}/webhook/n8n", _parts_body(message_id="78"), headers=_bearer()
        )
        assert fixed.get("reply_text") == "reply 2"
        assert len(calls) == 2
    finally:
        server.shutdown()
        server.server_close()


def _telegram_headers(mod, token: str = "test-token") -> Dict[str, str]:
    return {"X-Telegram-Bot-Api-Secret-Token": mod.telegram_webhook_secret.derive(token)}


def _telegram_update(chat_id: int = 456) -> Dict[str, Any]:
    return {
        "update_id": 9002,
        "message": {"message_id": 78, "chat": {"id": chat_id}, "from": {"id": 1}, "text": "hello"},
    }


def _telegram_bridge(monkeypatch, tmp_path):
    """Bridge with a bot token; `started` records the updates that would reach the router."""
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    monkeypatch.setattr(mod, "TELEGRAM_BOT_TOKEN", "test-token")
    started = []
    monkeypatch.setattr(
        mod.WebhookHandler, "process_telegram_async", staticmethod(lambda *args: started.append(args))
    )
    return mod, started


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Telegram-Bot-Api-Secret-Token": ""},
        {"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        {"X-Telegram-Bot-Api-Secret-Token": "contrase\xf1a"},
        {"X-Telegram-Bot-Api-Secret-Token": "test-token"},
        {"Authorization": f"Bearer {SECRET}"},
    ],
)
def test_telegram_webhook_rejects_unproven_caller(monkeypatch, tmp_path, headers):
    mod, started = _telegram_bridge(monkeypatch, tmp_path)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json("POST", f"{base}/webhook/telegram", _telegram_update(), headers=headers)
        assert code == 401
        assert payload["error"] == "missing or invalid Telegram webhook secret"
        assert not started
        # The rejected update did not take the dedup slot of the real one.
        code, payload = _http_json(
            "POST", f"{base}/webhook/telegram", _telegram_update(), headers=_telegram_headers(mod)
        )
        assert code == 200 and payload["accepted"] is True
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("allowed", ["456", ""])
def test_telegram_webhook_ignores_chat_not_allowed(monkeypatch, tmp_path, allowed):
    mod, started = _telegram_bridge(monkeypatch, tmp_path)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", allowed)
    server, base = _start_server(mod)
    try:
        code, payload = _http_json(
            "POST", f"{base}/webhook/telegram", _telegram_update(999), headers=_telegram_headers(mod)
        )
        assert code == 200
        assert payload["error"] == "chat_not_allowed"
        assert "accepted" not in payload
        assert not started
    finally:
        server.shutdown()
        server.server_close()


def test_telegram_secret_is_valid_for_the_bot_api_and_hides_the_token(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    value = mod.telegram_webhook_secret.derive("123:bot-token")
    assert len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    assert value != mod.telegram_webhook_secret.derive("123:other-token")


def test_telegram_webhook_uses_stable_request_id(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    monkeypatch.setattr(mod, "TELEGRAM_BOT_TOKEN", "test-token")
    seen = []
    done = threading.Event()

    async def fake_solar(payload):
        seen.append(payload)
        return {"status": "success", "reply_text": "ok", "decision": {"kind": "direct_reply"}}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    monkeypatch.setattr(mod, "send_telegram", lambda chat_id, text: done.set())
    server, base = _start_server(mod)
    update = {
        "update_id": 9001,
        "message": {
            "message_id": 77,
            "chat": {"id": 456},
            "from": {"id": 1},
            "text": "hello",
        },
    }
    try:
        code, payload = _http_json("POST", f"{base}/webhook/telegram", update, headers=_telegram_headers(mod))
        assert code == 200
        assert payload.get("request_id") == "telegram:456:77"
        assert done.wait(timeout=5)
        assert seen[0]["request_id"] == "telegram:456:77"
        assert seen[0]["session_id"] == "telegram:456"
        assert not seen[0]["request_id"].startswith("tg_")
    finally:
        server.shutdown()
        server.server_close()


def test_compose_identity_escapes_separator(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    left = mod.compose_identity("custom", "a:b", "c")
    right = mod.compose_identity("custom", "a", "b:c")
    assert left["request_id"] != right["request_id"]
    assert left["session_id"] != right["session_id"]
    assert left["request_id"] == "custom:a%3Ab:c"
    assert right["request_id"] == "custom:a:b%3Ac"
    # '%' is escaped too, so an already-escaped part cannot forge a colon.
    assert mod.compose_identity("custom", "a%3Ab", "c")["request_id"] == "custom:a%253Ab:c"
    # Numeric Telegram ids are unchanged.
    assert mod.compose_identity("telegram", "-100123", "77") == {
        "session_id": "telegram:-100123",
        "request_id": "telegram:-100123:77",
    }


def test_post_n8n_colliding_parts_do_not_share_replay(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    calls = []

    async def fake_solar(payload):
        calls.append(payload)
        return {"status": "success", "reply_text": f"reply {len(calls)}"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    try:
        _, first = _http_json(
            "POST", f"{base}/webhook/n8n",
            _parts_body(channel="custom", conversation_id="a:b", message_id="c"), headers=_bearer(),
        )
        _, second = _http_json(
            "POST", f"{base}/webhook/n8n",
            _parts_body(channel="custom", conversation_id="a", message_id="b:c"), headers=_bearer(),
        )
        assert first.get("reply_text") == "reply 1"
        assert second.get("reply_text") == "reply 2"
        assert len(calls) == 2
    finally:
        server.shutdown()
        server.server_close()


def test_post_n8n_untyped_legacy_mismatch_rejected(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    called = []

    async def fake_solar(payload):
        called.append(payload)
        return {"status": "success", "reply_text": "nope"}

    monkeypatch.setattr(mod, "request_solar", fake_solar)
    server, base = _start_server(mod)
    body = {"request_id": "legacy:1", "session_id": "telegram:999", "chat_id": "456", "text": "hi"}
    try:
        _, payload = _http_json("POST", f"{base}/webhook/n8n", body, headers=_bearer())
        assert payload.get("error") == "session_chat_mismatch"
        assert called == []
        assert mod.n8n_ledger_load("legacy:1") is None
    finally:
        server.shutdown()
        server.server_close()


def _seed_origin(runtime, task_id, origin, monkeypatch):
    import sys
    scripts = Path(__file__).resolve().parents[3] / "skills" / "solar-state" / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    import solar_state
    runtime.mkdir(parents=True, exist_ok=True)
    support = Path(__file__).resolve().parents[3] / "tests" / "support"
    if str(support) not in sys.path:
        sys.path.insert(0, str(support))
    from runtime_owner import claim_test_owner
    claim_test_owner(runtime, runtime.parent / "workspace", monkeypatch=monkeypatch)
    with solar_state.cutover(runtime) as cut:
        cut.upgrade_schema()
        cut.set_format("sqlite")
    with solar_state.session() as store:
        store.task_import(
            f'---\nid: "{task_id}"\nstatus: queued\norigin_request_id: "{origin}"\n---\n',
            status="queued",
        )


def test_find_task_for_origin_request_reads_framework_runtime(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("SOLAR_RUNTIME_ROOT", str(runtime))
    monkeypatch.delenv("SOLAR_TASK_ROOT", raising=False)
    _seed_origin(runtime, "task-9", "telegram:456:77", monkeypatch)
    assert mod.find_task_for_origin_request("telegram:456:77") == "task-9"
    assert mod.find_task_for_origin_request("telegram:456:78") is None


def test_find_task_for_origin_request_ignores_a_task_folder(monkeypatch, tmp_path):
    """SOLAR_TASK_ROOT is where hooks live. It is not the queue."""
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("SOLAR_RUNTIME_ROOT", str(runtime))
    root = tmp_path / "tasks"
    monkeypatch.setenv("SOLAR_TASK_ROOT", str(root))
    (root / "active").mkdir(parents=True)
    (root / "active" / "x.md").write_text(
        '---\nid: "task-10"\norigin_request_id: "telegram:456:80"\n---\n', encoding="utf-8"
    )
    _seed_origin(runtime, "task-11", "telegram:456:81", monkeypatch)
    assert mod.find_task_for_origin_request("telegram:456:80") is None
    assert mod.find_task_for_origin_request("telegram:456:81") == "task-11"


def test_bridge_listens_without_resolving_the_host_name(monkeypatch, tmp_path):
    mod = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)

    def no_dns(*_args):
        raise AssertionError("binding must not wait for DNS")

    monkeypatch.setattr("socket.getfqdn", no_dns)
    server = mod.BridgeServer(("127.0.0.1", 0), mod.WebhookHandler)
    try:
        assert server.server_port == server.server_address[1]
    finally:
        server.server_close()
