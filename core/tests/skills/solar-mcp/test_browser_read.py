"""Scoped browser read: registered origin, pinned script, declared fields, against a fake DevTools endpoint."""
import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import browser_read
import operations
from mcp_helpers import execute


class FakeBrowser:
    """A DevTools endpoint whose page answers `Runtime.evaluate` from a scripted list."""

    def __init__(self, reads, navigation=None, tabs=(), redirect_to=None, navigate_error=None,
                 stream=False, drip=False, close_failures=0, late_requests=(), garbage=False,
                 navigate_delay_evaluates=0, location_on_attach=None, land_url=None,
                 spa_hijack_url=None):
        self.reads = list(reads)
        self.redirect_to, self.navigate_error = redirect_to, navigate_error
        self.stream, self.drip, self.garbage = stream, drip, garbage
        self.close_failures, self.late_requests = close_failures, list(late_requests)
        self.navigate_delay_evaluates = navigate_delay_evaluates
        # Live location after socket connect may differ from /json/list (attach race).
        self.location_on_attach = dict(location_on_attach or {})
        # After Page.navigate commits, land on this URL (same-origin redirect) when set.
        self.land_url = land_url
        # Same-document URL change while navigate is still pending (history.replaceState).
        self.spa_hijack_url = spa_hijack_url
        self.late_sent = False
        # document requests the "browser" makes after Page.navigate (redirects, frames)
        self.navigation = list(navigation or [ENTRY["url"]])
        self.tabs = list(tabs)
        self.navigated, self.closed, self.methods, self.decisions = [], [], [], []
        self.methods_by_target = []   # (target id, method) so multi-tab tests name the socket
        self.urls = {}                # current page URL per target (updated on navigate)
        self.leave_marks = {}         # target_id -> ephemeral leave mark on that document
        self.script_runs = 0          # evaluates that invoked the owner's script (not gated)
        self.suppressed_scripts = 0   # wrapper leave-mark gate: data null, script not run
        self.stamp_fails = False      # the leave stamp evaluates with a JS exception
        self._pending_nav = {}
        self._delay_left = {}
        self.created = False    # the read's own tab exists only after /json/new
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _json(self, body):
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/json/version" and outer.redirect_to:
                    self.send_response(302)
                    self.send_header("Location", outer.redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/json/version":
                    return self._json({"Browser": "fake"})
                if self.path == "/json/list":
                    own = [] if "tab-1" in outer.closed or not outer.created else [
                        {"type": "page", "id": "tab-1", "url": ENTRY["url"]}]
                    return self._json(outer.tabs + own)
                if self.path.startswith("/json/close/"):
                    if outer.fail_close():
                        return self.send_error(500)
                    outer.closed.append(self.path.rsplit("/", 1)[1])
                    return self._json("Target is closing")
                if self.headers.get("Upgrade") == "websocket":
                    return outer.serve_socket(self)
                self.send_error(404)

            def do_PUT(self):
                if self.headers.get("Content-Length") != "0":
                    return self.send_error(411)   # Chrome refuses a body-less PUT without it
                if self.path.startswith("/json/new"):
                    outer.created = True
                    return self._json({"id": "tab-1", "webSocketDebuggerUrl":
                                       f"ws://127.0.0.1:{outer.port}/devtools/page/tab-1"})
                self.send_error(404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def fail_close(self):
        if self.close_failures > 0:
            self.close_failures -= 1
            return True
        return False

    def _set_url(self, target_id, url, *, new_document=False):
        self.urls[target_id] = url
        if new_document:
            self.leave_marks.pop(target_id, None)
        for tab in self.tabs:
            if tab.get("id") == target_id:
                tab["url"] = url

    def serve_socket(self, handler):
        key = handler.headers["Sec-WebSocket-Key"]
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest())
        handler.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                            b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")
        handler.wfile.flush()
        sock = handler.connection
        target_id = handler.path.rsplit("/", 1)[-1]
        if target_id not in self.urls:
            for tab in self.tabs:
                if tab.get("id") == target_id:
                    self.urls[target_id] = tab.get("url") or "about:blank"
                    break
            else:
                self.urls[target_id] = "about:blank"
        while True:
            head = self._exact(sock, 2)
            if not head:
                return
            size = head[1] & 0x7F
            if size == 126:
                size = struct.unpack(">H", self._exact(sock, 2))[0]
            mask = self._exact(sock, 4)
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(self._exact(sock, size)))
            message = json.loads(data)
            self.methods.append(message["method"])
            self.methods_by_target.append((target_id, message["method"]))
            result = {}
            if self.garbage and message["method"] == "Page.enable":
                self._send_text(sock, "this is not json")
            if self.drip and message["method"] == "Page.enable":
                try:   # the header of a 200-byte frame, then one byte at a time, never finishing
                    sock.sendall(bytes([0x81, 126]) + struct.pack(">H", 200))
                    while True:
                        sock.sendall(b"x")
                        time.sleep(0.02)
                except OSError:
                    return
            if message["method"] == "Page.close" and not self.fail_close():
                self.closed.append("tab-1")
            if self.stream and message["method"] == "Page.enable":
                try:   # a page that never answers and never stops talking
                    while True:
                        self._send(sock, {"method": "Network.dataReceived", "params": {}})
                        time.sleep(0.01)
                except OSError:
                    return
            if message["method"] == "Page.navigate":
                nav_url = message["params"]["url"]
                self.navigated.append(nav_url)
                if self.navigate_error:
                    result = {"errorText": self.navigate_error}
                else:
                    land = self.land_url if (self.land_url and nav_url != "about:blank") else nav_url
                    if self.navigate_delay_evaluates > 0 and nav_url != "about:blank":
                        self._pending_nav[target_id] = land
                        self._delay_left[target_id] = self.navigate_delay_evaluates
                        if self.spa_hijack_url:
                            # Same document, new URL (SPA): leave mark must stay.
                            self._set_url(target_id, self.spa_hijack_url, new_document=False)
                    else:
                        self._set_url(target_id, land, new_document=nav_url != "about:blank")
                for number, url in enumerate(["about:blank"] if nav_url == "about:blank"
                                             else self.navigation):
                    self._send(sock, {"method": "Fetch.requestPaused", "params": {
                        "requestId": f"r{number}", "resourceType": "Document", "request": {"url": url}}})
            if message["method"] in ("Fetch.continueRequest", "Fetch.failRequest"):
                self.decisions.append((message["method"], message["params"]["requestId"]))
            if message["method"] == "Runtime.evaluate":
                expr = (message.get("params") or {}).get("expression") or ""
                if expr.strip() == browser_read._LOCATION_PROBE:
                    override = self.location_on_attach.get(target_id)
                    if override is not None:
                        value = dict(override)
                    else:
                        href = self.urls.get(target_id, "about:blank")
                        value = {"origin": browser_read._origin_of(href), "href": href}
                elif _leave_stamp_from_expression(expr) is not None:
                    if self.stamp_fails:
                        self._send(sock, {"id": message["id"], "result": {
                            "result": {"type": "undefined"}, "exceptionDetails": {"text": "boom"}}})
                        continue
                    self.leave_marks[target_id] = _leave_stamp_from_expression(expr)
                    value = None
                else:
                    href = self.urls.get(target_id, ENTRY["url"])
                    leave = _leave_mark_from_expression(expr)
                    if leave is not None and self.leave_marks.get(target_id) == leave:
                        self.suppressed_scripts += 1
                        value = {"origin": browser_read._origin_of(href) if href not in (
                            "about:blank", "") else "null", "href": href, "data": None}
                    else:
                        self.script_runs += 1
                        value = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
                        value = dict(value)
                        if "href" not in value:
                            value["href"] = href
                    # Commit a delayed navigation only after this evaluate still saw the old document.
                    if target_id in self._delay_left and self._delay_left[target_id] > 0:
                        self._delay_left[target_id] -= 1
                        if self._delay_left[target_id] == 0:
                            self._set_url(target_id, self._pending_nav.pop(target_id),
                                          new_document=True)
                result = {"result": {"value": value}}
            self._send(sock, {"id": message["id"], "result": result})
            if message["method"] == "Runtime.evaluate" and not self.late_sent:
                expr = (message.get("params") or {}).get("expression") or ""
                if expr.strip() != browser_read._LOCATION_PROBE:
                    self.late_sent = True
                    for number, url in enumerate(self.late_requests):   # requests that arrive between reads
                        self._send(sock, {"method": "Fetch.requestPaused", "params": {
                            "requestId": f"late{number}", "resourceType": "Document",
                            "request": {"url": url}}})

    @staticmethod
    def _send_text(sock, text):
        data = text.encode()
        sock.sendall(bytes([0x81, len(data)]) + data)

    @staticmethod
    def _send(sock, body):
        reply = json.dumps(body).encode()
        frame = bytes([0x81]) + (bytes([len(reply)]) if len(reply) < 126
                                 else bytes([126]) + struct.pack(">H", len(reply)))
        sock.sendall(frame + reply)

    @staticmethod
    def _exact(sock, count):
        out = b""
        while len(out) < count:
            chunk = sock.recv(count - len(out))
            if not chunk:
                return b""
            out += chunk
        return out


ORIGIN = "https://app.example.test"
FIELDS = {"status": {"type": "string", "enum": ["active"]}, "visible_chats": {"type": "integer"}}
ENTRY = dict(name="sample", origin=ORIGIN, url=ORIGIN + "/", script="() => ({})", fields=FIELDS,
             refusals=["session_expired"])


def _leave_mark_from_expression(expression: str):
    """The leave-mark JSON value embedded by read_expression, or None when unrestricted."""
    if "__LEAVE_MARK__" in expression or "Symbol.for('solar.browserRead.leave')" not in expression:
        return None
    needle = "=== "
    pos = expression.find(needle)
    if pos < 0:
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(expression, pos + len(needle))
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def _leave_stamp_from_expression(expression: str):
    """Mark value from `_mark_leave_document`, or None when this evaluate is something else."""
    prefix = f"void (window[Symbol.for({json.dumps(browser_read._LEAVE_SYMBOL)})] = "
    if not expression.startswith(prefix):
        return None
    try:
        value, _ = json.JSONDecoder().raw_decode(expression, len(prefix))
    except ValueError:
        return None
    return value if isinstance(value, str) else None


def page(origin=ORIGIN, data=None, href=None):
    """What the wrapper evaluates to: the page's origin, href, and what the script returned there."""
    out = {"origin": origin, "data": data}
    if href is not None:
        out["href"] = href
    return out


def loading():
    return page(data={"ready": False})


def ready(chats):
    return page(data={"ready": True, "status": "active", "visible_chats": chats})


def refused(code="session_expired"):
    return page(data={"ready": True, "refused": code})


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("SOLAR_BROWSER_PROFILE_DIR", str(tmp_path / "profile"))
    monkeypatch.setattr(browser_read, "_POLL_SECONDS", 0)


@pytest.fixture
def endpoint(monkeypatch):
    made = []

    def start(reads, **options):
        fake = FakeBrowser(reads, **options)
        made.append(fake)
        monkeypatch.setenv("SOLAR_BROWSER_DEBUG_HOST", "127.0.0.1")
        monkeypatch.setenv("SOLAR_BROWSER_DEBUG_PORT", str(fake.port))
        return fake

    yield start
    for fake in made:
        fake.server.shutdown()


def read(deadline=3.0, **kw):
    return browser_read.scoped_read(ENTRY, deadline=deadline, poll=0, **kw)


def error_code(call):
    with pytest.raises(browser_read.OperationError) as caught:
        call()
    return caught.value.code


def test_authenticated_inbox_returns_status_qr_and_count(endpoint):
    fake = endpoint([loading(), ready(7)])
    assert read() == {"read": "sample", "data": {"status": "active", "visible_chats": 7}}
    assert fake.navigated == [ENTRY["url"]]
    assert fake.closed == ["tab-1"]


def test_authenticated_empty_inbox_is_a_result_not_a_failure(endpoint):
    endpoint([ready(0)])
    assert read() == {"read": "sample", "data": {"status": "active", "visible_chats": 0}}


def test_a_refusal_the_script_reports_is_a_distinct_failure(endpoint):
    fake = endpoint([refused()])
    with pytest.raises(browser_read.OperationError) as caught:
        read()
    assert caught.value.code == "browser_read_refused"
    assert "sample: session_expired" in str(caught.value)
    assert fake.closed == ["tab-1"]


@pytest.mark.parametrize("code", ["unlisted", "has space", "x" * 200, "", None, 7, "Session text from the page"])
def test_only_a_refusal_the_owner_registered_may_leave(endpoint, code):
    endpoint([page(data={"ready": True, "refused": code})])
    assert error_code(read) in ("browser_read_failed",)


def test_only_declared_fields_leave_the_module(endpoint):
    endpoint([page(data={"ready": True, "status": "active", "visible_chats": 3,
                         "message": "hello from a chat", "token": "secret"})])
    assert read()["data"] == {"status": "active", "visible_chats": 3}


@pytest.mark.parametrize("data", [
    {"ready": True, "status": "active", "visible_chats": "3"},      # wrong type
    {"ready": True, "status": "active", "visible_chats": True},     # a bool is not an integer
    {"ready": True, "status": "open", "visible_chats": 3},          # outside the enum
    {"ready": True, "status": "active"},                            # a declared field is missing
])
def test_a_field_that_does_not_match_its_declaration_fails(endpoint, data):
    endpoint([page(data=data)])
    assert error_code(read) == "browser_read_failed"


def test_page_that_never_loads_is_a_read_failure(endpoint):
    endpoint([loading()])
    assert error_code(lambda: read(deadline=0.2)) == "browser_read_failed"


def test_other_origin_is_denied_and_nothing_is_returned(endpoint):
    fake = endpoint([page(origin="https://example.com", data={"ready": True, "status": "active", "visible_chats": 3})])
    assert error_code(read) == "browser_scope_denied"
    assert fake.closed == ["tab-1"]


def test_only_navigate_and_the_fixed_expression_reach_the_page(endpoint):
    fake = endpoint([ready(1)])
    read()
    assert set(fake.methods) <= {"Page.enable", "Fetch.enable", "Page.navigate", "Runtime.evaluate",
                                 "Fetch.continueRequest", "Fetch.failRequest"}


def test_the_allowed_origin_navigation_continues(endpoint):
    fake = endpoint([ready(1)])
    read()
    assert fake.decisions == [("Fetch.continueRequest", "r0")]


def test_a_redirect_outside_the_origin_is_refused_before_it_loads(endpoint):
    fake = endpoint([page(origin="null")],
                    navigation=[ENTRY["url"], "https://example.com/phish"])
    assert error_code(read) == "browser_scope_denied"
    assert fake.decisions == [("Fetch.continueRequest", "r0"), ("Fetch.failRequest", "r1")]
    assert fake.closed == ["tab-1"]


def test_a_blocked_frame_does_not_fail_a_page_that_reached_the_origin(endpoint):
    fake = endpoint([ready(2)],
                    navigation=[ENTRY["url"], "https://tracker.example/frame"])
    assert read()["data"]["visible_chats"] == 2
    assert ("Fetch.failRequest", "r1") in fake.decisions


@pytest.mark.parametrize("loading", ["", "null", "about:blank"])
def test_a_page_still_loading_is_not_a_scope_denial(endpoint, loading):
    endpoint([page(origin=loading), ready(4)])
    assert read()["data"]["visible_chats"] == 4


def test_a_partial_list_is_not_returned_before_it_settles(endpoint):
    endpoint([ready(1), ready(9)])
    assert read()["data"]["visible_chats"] == 9


def test_a_second_read_waits_for_the_first_and_gives_up_at_the_deadline(endpoint):
    endpoint([ready(1)])
    held = browser_read._acquire(time.monotonic() + 1)
    try:
        assert error_code(lambda: read(deadline=0.3)) == "browser_read_failed"
    finally:
        held.close()
    assert read()["data"]["visible_chats"] == 1


def test_the_wrapper_checks_the_origin_before_the_script_runs():
    expression = browser_read.read_expression(ORIGIN, "() => ({marker: 1})")
    assert "location.origin" in expression and '"https://app.example.test"' in expression
    assert "location.href" in expression
    assert expression.index("origin !==") < expression.index("marker")
    # the script is substituted last: its own text is never rescanned for placeholders
    tricky = browser_read.read_expression(ORIGIN, "() => '__ORIGIN__'")
    assert tricky.count("'__ORIGIN__'") == 1
    # leave mark is compared before the script body is invoked
    gated = browser_read.read_expression(ORIGIN, "() => ({marker: 1})", leave_mark="tok")
    assert "Symbol.for('solar.browserRead.leave')" in gated
    assert gated.index("Symbol.for") < gated.index("marker")
    assert json.dumps("tok") in gated


def test_same_page_normalizes_empty_path_and_ignores_fragment():
    assert browser_read._same_page(ORIGIN, ORIGIN + "/")
    assert browser_read._same_page(ORIGIN + "/", ORIGIN + "/#section")
    assert not browser_read._same_page(ORIGIN + "/", ORIGIN + "/?filter=unread")
    assert not browser_read._same_page(ORIGIN + "/a", ORIGIN + "/b")
    # Chrome collapses . and .. in location.href; comparison matches without rewriting navigate
    assert browser_read._same_page(ORIGIN + "/a/../b", ORIGIN + "/b")
    assert browser_read._same_page(ORIGIN + "/a/./c", ORIGIN + "/a/c")
    # Chrome keeps empty path segments; posixpath.normpath would wrongly equate these
    assert not browser_read._same_page(ORIGIN + "/a//b", ORIGIN + "/a/b")
    # Chrome serializes /a/. as /a/, not /a
    assert browser_read._same_page(ORIGIN + "/a/.", ORIGIN + "/a/")
    assert not browser_read._same_page(ORIGIN + "/a/.", ORIGIN + "/a")
    assert browser_read._same_page(ORIGIN + "/a/%2e", ORIGIN + "/a/")
    assert browser_read._same_page(ORIGIN + "/a/%2e%2e/b", ORIGIN + "/b")


def test_same_page_encodes_raw_characters_like_chrome():
    assert browser_read._same_page(ORIGIN + "/café", ORIGIN + "/caf%C3%A9")
    assert browser_read._same_page(ORIGIN + "/a b", ORIGIN + "/a%20b")
    assert browser_read._same_page(ORIGIN + "/a\\b", ORIGIN + "/a/b")
    assert browser_read._same_page(ORIGIN + "/?q=a b", ORIGIN + "/?q=a%20b")
    assert browser_read._same_page(ORIGIN + "/?q=café", ORIGIN + "/?q=caf%C3%A9")
    # still distinct pages
    assert not browser_read._same_page(ORIGIN + "/", ORIGIN + "/?")
    assert not browser_read._same_page(ORIGIN + "/café", ORIGIN + "/cafe")
    assert not browser_read._same_page(ORIGIN + "/a b", ORIGIN + "/a%2Fb")


def test_page_identity_matches_chrome_url_pathname():
    """Python path keys must agree with Node/Chrome URL pathname for the same inputs."""
    cases = ["/a//b", "/a/b", "/a/.", "/a/./", "/a", "/a/", "/a/../b", "/a/./c",
             "/a/%2e", "/a/%2e%2e", "/a/%2E", "/a//", "/",
             "/café", "/caf%C3%A9", "/a b", "/a%20b", "/a\\b", "/a\\..\\b", "/日本"]
    script = (
        "const p=process.argv[1]; const u=new URL('https://example.test'); u.pathname=p;"
        "process.stdout.write(u.pathname);"
    )
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    for path in cases:
        node = subprocess.run(["node", "-e", script, path], capture_output=True, text=True,
                              check=True, timeout=10)
        if path.isascii() and " " not in path and "\\" not in path:
            assert browser_read._canonicalize_path(path) == node.stdout, path
        # the full page key (raw characters encoded, `\\` as `/`) agrees with Chrome too
        key = browser_read._page_identity("https://example.test" + path)[2]
        assert key == node.stdout, path


def test_unavailable_browser_is_distinct(monkeypatch):
    monkeypatch.setenv("SOLAR_BROWSER_DEBUG_PORT", "9")
    monkeypatch.setattr(browser_read, "_ensure", lambda flag, timeout=0, root=None, settings=None: False)
    assert error_code(read) == "browser_unavailable"


def test_started_browser_is_stopped_but_a_running_one_is_left(endpoint, monkeypatch):
    calls = []
    monkeypatch.setattr(browser_read, "_ensure", lambda flag, timeout=0, root=None, settings=None: calls.append(flag) or True)
    endpoint([ready(1)])
    read()
    assert calls == []   # already running: neither started nor stopped

    state = {"up": False}
    fake = endpoint([ready(1)])
    real = browser_read._ready
    monkeypatch.setattr(browser_read, "_ready", lambda url, timeout=0: state["up"] and real(url))
    monkeypatch.setattr(browser_read, "_ensure",
                        lambda flag, timeout=0, root=None, settings=None: calls.append(flag) or state.update(up=flag == "--start") or True)
    read()
    assert calls == ["--start", "--stop"]
    assert fake.closed == ["tab-1"]


def user_tab(fake, tab_id="user-1", path="/chats"):
    """A tab of the registered origin that was open before the read (the user's, not ours)."""
    tab = {"type": "page", "id": tab_id, "url": ORIGIN + path,
           "webSocketDebuggerUrl": f"ws://127.0.0.1:{fake.port}/devtools/page/{tab_id}"}
    fake.tabs.append(tab)
    return tab


def test_a_tab_of_the_origin_that_was_already_open_is_reused_and_left_open(endpoint):
    fake = endpoint([ready(4)])
    user_tab(fake)
    assert read() == {"read": "sample", "data": {"status": "active", "visible_chats": 4}}
    assert not fake.created and fake.closed == []
    assert fake.navigated == [ENTRY["url"]]      # the user's tab was on /chats, the read is on /
    assert "Fetch.enable" not in fake.methods


def test_a_reused_tab_already_on_the_registered_page_is_not_navigated(endpoint):
    fake = endpoint([ready(2)])
    user_tab(fake, path="/")
    assert read() == {"read": "sample", "data": {"status": "active", "visible_chats": 2}}
    assert fake.navigated == [] and "Page.navigate" not in fake.methods
    assert not fake.created and fake.closed == []


def test_empty_path_and_slash_compare_equal_without_rewriting_the_registered_url(endpoint):
    """Chrome often shows `https://host/` while the registry may hold `https://host`."""
    fake = endpoint([ready(2)])
    user_tab(fake, path="/")
    entry = dict(ENTRY, url=ORIGIN)    # empty path; navigate must still use this exact string if needed
    assert browser_read.scoped_read(entry, deadline=3.0, poll=0)["data"]["visible_chats"] == 2
    assert fake.navigated == [] and "Page.navigate" not in fake.methods
    assert not fake.created and fake.closed == []


def test_a_fragment_does_not_make_a_reused_tab_another_page(endpoint):
    fake = endpoint([ready(2)])
    user_tab(fake, path="/#chat")
    read()
    assert fake.navigated == []


def test_a_different_query_is_another_page_and_navigates_to_the_registered_url(endpoint):
    fake = endpoint([ready(2)])
    user_tab(fake, path="/?filter=unread")
    assert read()["data"]["visible_chats"] == 2
    assert fake.navigated == [ENTRY["url"]]
    assert not fake.created and fake.closed == []


def test_a_reused_tab_that_cannot_reach_the_registered_page_fails_and_stays_open(endpoint):
    fake = endpoint([ready(2)], navigate_error="net::ERR_FAILED")
    user_tab(fake)
    assert error_code(read) == "browser_read_failed"
    assert fake.closed == [] and not fake.created


def test_a_reused_tab_redirect_outside_the_origin_is_denied_without_closing_or_fetch(endpoint):
    # No Fetch on a reused tab: a redirect (e.g. SSO) is only caught when the wrapper sees the origin.
    fake = endpoint([page(origin="https://sso.example.test", data=None)])
    user_tab(fake, path="/chats")
    assert error_code(read) == "browser_scope_denied"
    assert fake.closed == [] and not fake.created
    assert fake.navigated == [ENTRY["url"]]
    assert "Fetch.enable" not in fake.methods


def test_settlement_does_not_run_the_script_on_the_previous_page_after_navigate(endpoint):
    # At least STABLE_POLLS identical old-page polls must be suppressed; two would pass without a gate.
    delay = browser_read._STABLE_POLLS
    fake = endpoint([ready(9), ready(9), ready(9)], navigate_delay_evaluates=delay)
    user_tab(fake, path="/chats")
    assert read()["data"]["visible_chats"] == 9
    assert fake.navigated == [ENTRY["url"]]
    assert fake.urls.get("user-1") == ENTRY["url"]
    assert fake.suppressed_scripts >= delay
    assert fake.script_runs == browser_read._STABLE_POLLS
    assert "user-1" not in fake.leave_marks   # new document cleared the mark


def test_a_leave_stamp_that_throws_stops_the_read_before_navigating(endpoint):
    fake = endpoint([ready(9)])
    fake.stamp_fails = True
    user_tab(fake, path="/chats")
    assert error_code(read) == "browser_read_failed"
    assert fake.navigated == [] and fake.closed == [] and not fake.created


def test_spa_url_change_on_old_document_still_suppresses_script(endpoint):
    """history.replaceState to the registered URL must not lift the leave mark (064d555 defect)."""
    delay = browser_read._STABLE_POLLS
    fake = endpoint([ready(9), ready(9), ready(9)], navigate_delay_evaluates=delay,
                    spa_hijack_url=ENTRY["url"])
    user_tab(fake, path="/chats")
    assert read()["data"]["visible_chats"] == 9
    assert fake.navigated == [ENTRY["url"]]
    assert fake.suppressed_scripts >= delay
    assert fake.script_runs == browser_read._STABLE_POLLS


def test_redirect_back_to_previous_url_can_report_a_registered_refusal(endpoint):
    """New document that lands on the pre-navigate URL must still run (064d555 leave_href defect)."""
    fake = endpoint([refused()], land_url=ORIGIN + "/chats")
    user_tab(fake, path="/chats")
    assert error_code(read) == "browser_read_refused"
    assert fake.navigated == [ENTRY["url"]]
    assert fake.urls.get("user-1") == ORIGIN + "/chats"
    assert fake.script_runs >= 1
    assert fake.closed == [] and not fake.created


def test_double_slash_path_is_another_page_and_navigates(endpoint):
    fake = endpoint([ready(2)])
    user_tab(fake, path="/a/b")
    entry = dict(ENTRY, url=ORIGIN + "/a//b")
    assert browser_read.scoped_read(entry, deadline=3.0, poll=0)["data"]["visible_chats"] == 2
    assert fake.navigated == [ORIGIN + "/a//b"]


def test_trailing_dot_segment_matches_directory_slash_without_rewriting(endpoint):
    fake = endpoint([ready(2)])
    user_tab(fake, path="/a/")
    entry = dict(ENTRY, url=ORIGIN + "/a/.")
    assert browser_read.scoped_read(entry, deadline=3.0, poll=0)["data"]["visible_chats"] == 2
    assert fake.navigated == [] and "Page.navigate" not in fake.methods


def test_a_reused_tab_that_left_the_origin_before_attach_is_denied_without_navigating(endpoint):
    # /json/list still shows the origin; the live probe after connect sees the user moved away.
    fake = endpoint([ready(1)], location_on_attach={
        "user-1": {"origin": "https://elsewhere.example.test",
                   "href": "https://elsewhere.example.test/"}})
    user_tab(fake, path="/chats")
    assert error_code(read) == "browser_scope_denied"
    assert fake.navigated == []
    assert fake.closed == [] and not fake.created
    assert fake.script_runs == 0


def test_own_tab_same_origin_redirect_can_report_a_registered_refusal(endpoint):
    fake = endpoint([refused()], land_url=ORIGIN + "/login")
    assert error_code(read) == "browser_read_refused"
    assert fake.navigated == [ENTRY["url"]]
    assert fake.urls.get("tab-1") == ORIGIN + "/login"
    assert fake.closed == ["tab-1"]


def test_reused_tab_same_origin_redirect_can_report_a_registered_refusal(endpoint):
    fake = endpoint([refused()], land_url=ORIGIN + "/login")
    user_tab(fake, path="/chats")
    assert error_code(read) == "browser_read_refused"
    assert fake.navigated == [ENTRY["url"]]
    assert fake.urls.get("user-1") == ORIGIN + "/login"
    assert fake.closed == [] and not fake.created


def test_chrome_normalized_registered_url_is_already_on_page_without_rewriting_navigate(endpoint):
    """Registry may hold /a/../b while Chrome shows /b; compare equal, keep the registered string."""
    fake = endpoint([ready(2)])
    user_tab(fake, path="/b")
    entry = dict(ENTRY, url=ORIGIN + "/a/../b")
    assert browser_read.scoped_read(entry, deadline=3.0, poll=0)["data"]["visible_chats"] == 2
    assert fake.navigated == [] and "Page.navigate" not in fake.methods


def test_a_reused_tab_is_not_closed_when_the_read_fails(endpoint):
    fake = endpoint([refused()])
    user_tab(fake, path="/")
    assert error_code(read) == "browser_read_refused"
    assert fake.closed == [] and not fake.created


def test_a_reused_tab_that_never_becomes_readable_is_left_open(endpoint):
    fake = endpoint([loading()])
    user_tab(fake)
    assert error_code(lambda: read(deadline=1.0)) == "browser_read_failed"
    assert fake.closed == []


def test_several_tabs_of_the_origin_get_a_tab_of_their_own_and_none_is_touched(endpoint):
    fake = endpoint([ready(1)])
    user_tab(fake, "user-1")
    user_tab(fake, "user-2")
    assert read()["data"]["visible_chats"] == 1
    assert fake.created and fake.closed == ["tab-1"]    # only ours is closed
    assert fake.navigated == [ENTRY["url"]]
    assert "Fetch.enable" in fake.methods
    commanded = {target for target, method in fake.methods_by_target
                 if method in ("Page.navigate", "Runtime.evaluate", "Fetch.enable")}
    assert commanded == {"tab-1"}    # user sockets never receive commands


def test_a_tab_of_another_origin_or_kind_is_not_reused(endpoint):
    fake = endpoint([ready(2)], tabs=[
        {"type": "page", "id": "o", "url": "https://other.example.test/"},
        {"type": "service_worker", "id": "w", "url": ORIGIN + "/sw.js"},
        {"type": "page", "id": "look", "url": ORIGIN + ".evil.test/"}])
    assert read()["data"]["visible_chats"] == 2
    assert fake.created and fake.closed == ["tab-1"]


def test_a_tab_of_the_origin_without_a_debugging_socket_is_unavailable_not_replaced(endpoint):
    fake = endpoint([ready(1)], tabs=[{"type": "page", "id": "busy", "url": ORIGIN + "/chats"}])
    assert error_code(read) == "browser_unavailable"
    assert not fake.created and fake.closed == []


def test_the_published_contract_no_longer_has_an_ambiguity_error():
    contract = operations.OPERATIONS["browser.read"]
    assert "browser_tab_ambiguous" not in contract.errors
    assert "reused" in contract.effects and "none or several" in contract.effects


def test_a_failure_listing_the_open_tabs_is_unavailable_and_opens_nothing(endpoint, monkeypatch):
    fake = endpoint([ready(1)])
    real = browser_read._http

    def listing_fails(url, *a, **k):
        if "/json/list" in url:
            raise OSError("no list")
        return real(url, *a, **k)

    monkeypatch.setattr(browser_read, "_http", listing_fails)
    assert error_code(read) == "browser_unavailable"
    assert not fake.created and fake.closed == []


def test_a_reused_tab_that_is_found_off_the_origin_is_denied_after_the_move_and_left_open(endpoint):
    # Listed on /chats: Solar navigates to the registered URL, then the page is elsewhere.
    fake = endpoint([page(origin="https://elsewhere.example.test", data=None)])
    user_tab(fake)
    assert error_code(read) == "browser_scope_denied"
    assert fake.navigated == [ENTRY["url"]]
    assert fake.closed == [] and not fake.created


def test_a_tab_on_another_port_of_the_host_is_not_the_origin(endpoint):
    fake = endpoint([ready(3)], tabs=[{"type": "page", "id": "p", "url": ORIGIN + ":8443/"}])
    assert read()["data"]["visible_chats"] == 3
    assert fake.created and fake.closed == ["tab-1"]


def test_a_browser_started_here_is_not_stopped_over_a_reused_tab(endpoint, monkeypatch):
    calls, state = [], {"up": False}
    fake = endpoint([ready(1)])
    user_tab(fake)    # e.g. Chrome restored the profile's session when it started
    real = browser_read._ready
    monkeypatch.setattr(browser_read, "_ready", lambda url, timeout=0: state["up"] and real(url))
    monkeypatch.setattr(browser_read, "_ensure",
                        lambda flag, timeout=0, root=None, settings=None: calls.append(flag) or state.update(up=flag == "--start") or True)
    read()
    assert calls == ["--start"]    # no "--stop": the tab belongs to someone else
    assert fake.closed == []


def test_a_browser_started_here_with_two_tabs_of_the_origin_is_not_stopped(endpoint, monkeypatch):
    calls, state = [], {"up": False}
    fake = endpoint([ready(1)])
    user_tab(fake, "user-1")
    user_tab(fake, "user-2")
    real = browser_read._ready
    monkeypatch.setattr(browser_read, "_ready", lambda url, timeout=0: state["up"] and real(url))
    monkeypatch.setattr(browser_read, "_ensure",
                        lambda flag, timeout=0, root=None, settings=None: calls.append(flag) or state.update(up=flag == "--start") or True)
    assert read()["data"]["visible_chats"] == 1
    assert calls == ["--start"]    # the restored tabs are someone else's: the browser is left running
    assert fake.closed == ["tab-1"]    # only our own tab


def test_a_tab_list_that_is_not_a_list_means_no_tab_of_the_origin(endpoint, monkeypatch):
    fake = endpoint([ready(5)])
    real = browser_read._http

    def not_a_list(url, *a, **k):
        if "/json/list" in url and not fake.created:
            return {}
        return real(url, *a, **k)

    monkeypatch.setattr(browser_read, "_http", not_a_list)
    assert read()["data"]["visible_chats"] == 5
    assert fake.created and fake.closed == ["tab-1"]


def test_a_browser_started_here_is_kept_when_another_tab_is_open(endpoint, monkeypatch):
    calls, state = [], {"up": False}
    endpoint([ready(1)], tabs=[{"type": "page", "url": "https://example.org/"}])
    real = browser_read._ready
    monkeypatch.setattr(browser_read, "_ready", lambda url, timeout=0: state["up"] and real(url))
    monkeypatch.setattr(browser_read, "_ensure",
                        lambda flag, timeout=0, root=None, settings=None: calls.append(flag) or state.update(up=flag == "--start") or True)
    read()
    assert calls == ["--start"]


@pytest.mark.parametrize("host", ["example.com", "::1", "0.0.0.0"])
def test_non_local_debug_endpoint_is_refused(monkeypatch, host):
    monkeypatch.setenv("SOLAR_BROWSER_DEBUG_HOST", host)
    assert error_code(read) == "browser_unavailable"


def register(solar_env, **override):
    """Write a script file in the workspace and register it, as the owner would."""
    import hashlib
    script = solar_env.workspace / "planets" / "demo" / "skills" / "demo" / "read.js"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("() => ({ready: true, status: 'active', visible_chats: 1})", encoding="utf-8")
    entry = dict(origin=ORIGIN, url=ORIGIN + "/", script=str(script.relative_to(solar_env.workspace)),
                 sha256=hashlib.sha256(script.read_bytes()).hexdigest(), fields=FIELDS,
                 refusals=["session_expired"])
    entry.update(override)
    folder = solar_env.runtime / "mcp"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "browser-reads.json").write_text(json.dumps({"sample": entry}), encoding="utf-8")
    return script


def test_operation_accepts_only_the_name_of_a_read(solar_env, monkeypatch):
    monkeypatch.setitem(operations.HANDLERS, "browser.read",
                        lambda _a: pytest.fail("ran with invalid input"))
    for arguments in ({}, {"read": "sample", "url": "x"}, {"read": "sample", "script": "x"},
                      {"read": "sample", "origin": "x"}, {"read": "sample", "selector": "x"},
                      {"read": "not a name"}, {"read": 5}):
        body, error = execute("browser.read", arguments, approved=False)
        assert error and body["code"] == "invalid_arguments", (arguments, body)


def test_a_read_nobody_registered_is_refused(solar_env):
    body, error = execute("browser.read", {"read": "sample"}, approved=False)
    assert error and body["code"] == "browser_read_not_registered"


def test_a_registered_read_runs_its_pinned_script_and_maps_the_result(solar_env, monkeypatch):
    register(solar_env)
    seen = {}

    def fake_read(entry, **_):
        seen.update(entry)
        return {"read": entry["name"], "data": {"status": "active", "visible_chats": 1}}

    monkeypatch.setattr(browser_read, "scoped_read", fake_read)
    body, error = execute("browser.read", {"read": "sample"}, approved=False)
    assert not error, body
    assert body["result"] == {"read": "sample", "data": {"status": "active", "visible_chats": 1}}
    assert seen["origin"] == ORIGIN and "visible_chats: 1" in seen["script"]

    def refuse(entry, **_):
        raise browser_read.OperationError("browser_read_refused", "sample: session_expired")
    monkeypatch.setattr(browser_read, "scoped_read", refuse)
    body, error = execute("browser.read", {"read": "sample"}, approved=False)
    assert error and body["code"] == "browser_read_refused"


def test_a_script_that_changed_after_registration_is_refused_and_never_runs(solar_env, monkeypatch):
    script = register(solar_env)
    monkeypatch.setattr(browser_read, "scoped_read", lambda *_a, **_k: pytest.fail("ran a changed script"))
    script.write_text("() => ({ready: true, token: document.cookie})", encoding="utf-8")
    body, error = execute("browser.read", {"read": "sample"}, approved=False)
    assert error and body["code"] == "browser_read_changed"


@pytest.mark.parametrize("override", [
    dict(origin="http://app.example.test"),                     # not https
    dict(origin="https://app.example.test/path"),               # not a bare origin
    dict(url="https://elsewhere.example/"),                     # page on another origin
    dict(url="http://app.example.test/"),                       # page not https
    dict(fields={}),                                            # nothing declared
    dict(fields={"x": {"type": "object"}}),                     # type not allowed
    dict(fields={"t": {"type": "string"}}),                     # a free string could carry page text
    dict(fields={"t": {"type": "string", "enum": "active"}}),   # a string enum would match by substring
    dict(fields={"t": {"type": "string", "enum": []}}),
    dict(fields={"t": {"type": "string", "enum": [{"a": 1}]}}),
    dict(fields={"t": {"type": "integer", "enum": "12"}}),
    dict(fields={"t": {"type": "integer", "enum": None}}),             # a null enum is not a missing one
    dict(fields={"t": {"type": "boolean", "enum": None}}),
    dict(fields={"t": {"type": "boolean", "enum": [True]}}),
    dict(fields={"t": {"type": "integer", "enum": ["a"]}}),            # values must have the field's type
    dict(fields={"t": {"type": "string", "enum": [1]}}),
    dict(fields={"t": {"type": "string", "enum": [""]}}),             # values the answer filter would drop
    dict(fields={"t": {"type": "string", "enum": ["x" * 81]}}),
    dict(fields={"t": {"type": "string", "enum": ["a\nb"]}}),
    dict(fields={"t": {"type": "integer", "enum": [-1]}}),
    dict(fields={"t": {"type": "integer", "enum": [10**9 + 1]}}),
    dict(refusals="session_expired"),                           # must be a list
    dict(refusals=["has space"]),
    dict(refusals=[5]),
    dict(sha256="not-a-digest"),
    dict(script="../outside.js"),                               # escapes the workspace
])
def test_a_malformed_registration_is_refused(solar_env, monkeypatch, override):
    register(solar_env, **override)
    (solar_env.workspace.parent / "outside.js").write_text("() => ({})", encoding="utf-8")
    monkeypatch.setattr(browser_read, "scoped_read", lambda *_a, **_k: pytest.fail("ran"))
    body, error = execute("browser.read", {"read": "sample"}, approved=False)
    assert error and body["code"] == "browser_read_invalid", body


def test_a_symlinked_script_that_leaves_the_workspace_is_refused(solar_env, monkeypatch):
    import hashlib
    outside = solar_env.tmp_path / "elsewhere.js"
    outside.write_text("() => ({})", encoding="utf-8")
    link = solar_env.workspace / "planets" / "demo" / "link.js"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    register(solar_env, script="planets/demo/link.js", sha256=hashlib.sha256(outside.read_bytes()).hexdigest())
    monkeypatch.setattr(browser_read, "scoped_read", lambda *_a, **_k: pytest.fail("ran"))
    body, error = execute("browser.read", {"read": "sample"}, approved=False)
    assert error and body["code"] == "browser_read_invalid"


CHROME = next((p for p in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                           shutil.which("google-chrome") or "") if p and Path(p).is_file()), None)


@pytest.fixture
def served(tmp_path):
    """Synthetic pages served from http://127.0.0.1, so `location.origin` is a real http origin."""
    from functools import partial
    from http.server import SimpleHTTPRequestHandler
    handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
    handler.log_message = lambda *_: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), type("Quiet", (SimpleHTTPRequestHandler,), {
        "log_message": lambda *_: None,
        "__init__": lambda self, *a, **k: SimpleHTTPRequestHandler.__init__(self, *a, directory=str(tmp_path), **k)}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def run_expression(expression, dom, tmp_path, origin, prelude=""):
    (tmp_path / "p.html").write_text(
        f"<body>{dom}<script>{prelude}\ndocument.title=JSON.stringify({expression})"
        f";document.body.setAttribute('data-r',document.title)</script></body>")
    out = subprocess.run([CHROME, "--headless", "--no-first-run", f"--user-data-dir={tmp_path/'u'}",
                          "--dump-dom", f"{origin}/p.html"], capture_output=True, text=True, timeout=30).stdout
    raw = out.split("data-r=\"", 1)[1].split("\">", 1)[0].replace("&quot;", '"')
    return json.loads(raw)


def run_wrapper_in_node(expression, *, origin, href, prelude=""):
    """Observable wrapper execution without Chrome (notserial): same leave-mark semantics."""
    script = (
        f"const location = {{ origin: {json.dumps(origin)}, href: {json.dumps(href)} }};\n"
        f"const window = globalThis;\n"
        f"{prelude}\n"
        f"const got = {expression};\n"
        f"process.stdout.write(JSON.stringify(got));\n"
    )
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


SAMPLE_SCRIPT = """() => {
  const items = Array.from(document.querySelectorAll('#list [role="listitem"]'))
    .filter(item => item.querySelector('span[title]:not([title=""])'));
  return {ready: !!document.querySelector('#list'), visible_chats: items.length};
}"""


@pytest.mark.serial  # Keep real Chrome tests separate from parallel pytest workers.
@pytest.mark.skipif(not CHROME, reason="Chrome not installed")
@pytest.mark.parametrize("dom,expected", [
    ('<div id="list"><div role="listitem"><span title="A">A</span></div>'
     '<div role="listitem"><span title="">x</span></div><div role="listitem"><span title="B">B</span></div></div>',
     {"ready": True, "visible_chats": 2}),
    ('<div id="list"></div>', {"ready": True, "visible_chats": 0}),
    ('<div id="other"></div>', {"ready": False, "visible_chats": 0}),
])
def test_the_wrapper_runs_the_script_on_the_registered_origin(dom, expected, tmp_path, served):
    got = run_expression(browser_read.read_expression(served, SAMPLE_SCRIPT), dom, tmp_path, served)
    assert got["origin"] == served and got["data"] == expected


@pytest.mark.serial  # Keep real Chrome tests separate from parallel pytest workers.
@pytest.mark.skipif(not CHROME, reason="Chrome not installed")
def test_a_script_that_ends_in_a_line_comment_still_runs(tmp_path, served):
    got = run_expression(browser_read.read_expression(served, "() => ({ready: true, visible_chats: 1}) // fin"),
                         "", tmp_path, served)
    assert got["data"] == {"ready": True, "visible_chats": 1}


@pytest.mark.serial  # Keep real Chrome tests separate from parallel pytest workers.
@pytest.mark.skipif(not CHROME, reason="Chrome not installed")
def test_the_wrapper_never_runs_the_script_on_another_origin(tmp_path, served):
    dom = '<div id="list"><div role="listitem"><span title="A">A</span></div></div>'
    got = run_expression(browser_read.read_expression(ORIGIN, SAMPLE_SCRIPT), dom, tmp_path, served)
    # Wrong origin: script must not run (data null). href is still reported for settlement.
    assert got == {"origin": served, "href": f"{served}/p.html", "data": None}


def test_wrapper_leave_mark_blocks_even_after_same_document_url_change():
    """Observable (Node): replaceState-style href change must not invoke the script."""
    mark = "leave-token"
    expr = browser_read.read_expression(ORIGIN, "() => ({ready: true, visible_chats: 7})",
                                        leave_mark=mark)
    prelude = (
        f"window[Symbol.for('solar.browserRead.leave')] = {json.dumps(mark)};"
        f"location.href = {json.dumps(ORIGIN + '/')};"
    )
    got = run_wrapper_in_node(expr, origin=ORIGIN, href=ORIGIN + "/chats", prelude=prelude)
    assert got == {"origin": ORIGIN, "href": ORIGIN + "/", "data": None}


def test_wrapper_without_leave_mark_runs_even_on_previous_url():
    """Observable (Node): a new document (no mark) may run at the pre-navigate URL."""
    expr = browser_read.read_expression(ORIGIN, "() => ({ready: true, visible_chats: 3})",
                                        leave_mark="stale-other-read")
    got = run_wrapper_in_node(expr, origin=ORIGIN, href=ORIGIN + "/chats")
    assert got["data"] == {"ready": True, "visible_chats": 3}


@pytest.mark.serial  # Keep real Chrome tests separate from parallel pytest workers.
@pytest.mark.skipif(not CHROME, reason="Chrome not installed")
def test_the_wrapper_never_runs_the_script_while_the_leave_mark_is_present(tmp_path, served):
    dom = '<div id="list"><div role="listitem"><span title="A">A</span></div></div>'
    mark = "chrome-leave"
    prelude = (
        f"window[Symbol.for('solar.browserRead.leave')]={json.dumps(mark)};"
        f"history.replaceState(null,'','/hijacked');"
    )
    got = run_expression(browser_read.read_expression(served, SAMPLE_SCRIPT, leave_mark=mark),
                         dom, tmp_path, served, prelude=prelude)
    assert got["origin"] == served and got["data"] is None
    assert got["href"].endswith("/hijacked")


@pytest.mark.serial  # Keep real Chrome tests separate from parallel pytest workers.
@pytest.mark.skipif(not CHROME, reason="Chrome not installed")
def test_the_wrapper_runs_on_a_new_document_even_at_the_previous_url(tmp_path, served):
    dom = '<div id="list"><div role="listitem"><span title="A">A</span></div></div>'
    # New load: no leave mark on this document, even though leave_mark is set in the expression.
    got = run_expression(
        browser_read.read_expression(served, SAMPLE_SCRIPT, leave_mark="only-old-doc"),
        dom, tmp_path, served)
    assert got["origin"] == served and got["data"] == {"ready": True, "visible_chats": 1}

def test_a_blocked_frame_before_the_page_is_ready_is_not_a_denial(endpoint):
    endpoint([loading(), loading(), ready(3)],
             navigation=[ENTRY["url"], "https://tracker.example/frame"])
    assert read()["data"]["visible_chats"] == 3


def test_the_tab_is_closed_before_the_socket_is_dropped(endpoint, monkeypatch):
    order = []
    fake = endpoint([ready(1)])
    real_close = browser_read._Socket.close
    monkeypatch.setattr(browser_read._Socket, "close", lambda self: order.append("socket") or real_close(self))
    real_http = browser_read._http

    def http(url, *args, **kwargs):
        if "/json/close/" in url:
            order.append("tab")
        return real_http(url, *args, **kwargs)

    monkeypatch.setattr(browser_read, "_http", http)
    read()
    assert order.index("tab") < order.index("socket")
    assert fake.closed == ["tab-1"]


def test_a_browser_started_here_is_stopped_after_a_failed_first_close(endpoint, monkeypatch):
    calls, state = [], {"up": False}
    endpoint([ready(1)], close_failures=1)
    real = browser_read._ready
    monkeypatch.setattr(browser_read, "_ready", lambda url, timeout=0: state["up"] and real(url))
    monkeypatch.setattr(browser_read, "_ensure",
                        lambda flag, timeout=0, root=None, settings=None: calls.append(flag) or state.update(up=flag == "--start") or True)
    read()
    assert calls == ["--start", "--stop"]


def test_a_page_that_streams_events_forever_cannot_hold_the_lock_past_the_deadline(endpoint):
    endpoint([loading()], stream=True)
    started = time.monotonic()
    assert error_code(lambda: read(deadline=1.0)) == "browser_read_failed"
    assert time.monotonic() - started < 3.0
    held = browser_read._acquire(time.monotonic() + 0.5)   # the lock is free again
    held.close()


def test_a_redirect_from_the_debugging_endpoint_is_not_followed(monkeypatch):
    hits = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_error(404)

        def log_message(self, *_):
            pass

    other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=other.serve_forever, daemon=True).start()
    fake = FakeBrowser([ready(1)], redirect_to=f"http://127.0.0.1:{other.server_address[1]}/x")
    monkeypatch.setenv("SOLAR_BROWSER_DEBUG_PORT", str(fake.port))
    monkeypatch.setattr(browser_read, "_ensure", lambda flag, timeout=0, root=None, settings=None: False)
    try:
        assert error_code(read) == "browser_unavailable"
        assert hits == []
    finally:
        other.shutdown()
        fake.server.shutdown()


def test_a_navigation_error_fails_early_and_distinctly(endpoint):
    endpoint([loading()], navigate_error="net::ERR_INTERNET_DISCONNECTED")
    started = time.monotonic()
    assert error_code(lambda: read(deadline=30)) == "browser_read_failed"
    assert time.monotonic() - started < 5


def test_a_tab_without_a_debugging_socket_is_an_unavailable_browser(endpoint, monkeypatch):
    endpoint([loading()])
    real = browser_read._http
    monkeypatch.setattr(browser_read, "_http",
                        lambda url, *a, **k: {"id": "tab-1"} if "/json/new" in url else real(url, *a, **k))
    assert error_code(read) == "browser_unavailable"


def test_the_read_lock_directory_is_created_and_a_bad_one_is_a_distinct_error(endpoint, monkeypatch, tmp_path):
    endpoint([ready(1)])
    monkeypatch.setenv("SOLAR_BROWSER_PROFILE_DIR", str(tmp_path / "missing" / "profile"))
    assert read()["data"]["visible_chats"] == 1
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("SOLAR_BROWSER_PROFILE_DIR", str(blocker / "profile"))
    assert error_code(read) == "browser_unavailable"


def test_the_socket_is_kept_until_the_tab_close_is_confirmed(endpoint, monkeypatch):
    order = []
    fake = endpoint([ready(1)], close_failures=2)
    real_close = browser_read._Socket.close
    monkeypatch.setattr(browser_read._Socket, "close",
                        lambda self: order.append(("socket", list(fake.closed))) or real_close(self))
    read(deadline=6.0)
    assert fake.closed == ["tab-1"]
    assert order == [("socket", ["tab-1"])]       # dropped only after the close was confirmed


def test_a_close_that_never_succeeds_is_an_error_not_a_success(endpoint):
    fake = endpoint([ready(1)], close_failures=999)
    started = time.monotonic()
    assert error_code(lambda: read(deadline=2.0)) == "browser_unavailable"
    assert time.monotonic() - started < 2.4          # inside the total deadline
    assert fake.closed == []
    held = browser_read._acquire(time.monotonic() + 0.5)   # and the lock is free
    held.close()


def test_an_exhausted_cleanup_budget_frees_the_lock_inside_the_total_deadline(endpoint, monkeypatch):
    calls, state = [], {"up": False}
    endpoint([ready(1)], close_failures=999)
    real_http, real_ready = browser_read._http, browser_read._ready

    def slow_http(url, *args, **kwargs):
        if "/json/close/" in url:
            time.sleep(0.4)             # each attempt eats the reserve
        return real_http(url, *args, **kwargs)

    monkeypatch.setattr(browser_read, "_http", slow_http)
    monkeypatch.setattr(browser_read, "_ready", lambda url, timeout=0: state["up"] and real_ready(url))
    monkeypatch.setattr(browser_read, "_ensure",
                        lambda flag, timeout=0, root=None, settings=None: calls.append(flag) or state.update(up=flag == "--start") or True)
    started = time.monotonic()
    assert error_code(lambda: read(deadline=2.0)) == "browser_unavailable"
    assert time.monotonic() - started < 2.6
    assert calls == ["--start"]          # no time left to stop it: it is left running, never over the deadline
    held = browser_read._acquire(time.monotonic() + 0.5)
    held.close()


def test_a_page_that_drips_one_frame_forever_cannot_hold_the_read(endpoint):
    endpoint([loading()], drip=True)
    started = time.monotonic()
    assert error_code(lambda: read(deadline=1.0)) == "browser_read_failed"
    assert time.monotonic() - started < 3.0
    held = browser_read._acquire(time.monotonic() + 0.5)
    held.close()


def test_an_http_body_that_drips_is_cut_at_the_deadline():
    class Drip(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            try:
                for _ in range(1000):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Drip)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        started = time.monotonic()
        with pytest.raises(OSError):
            browser_read._http(f"http://127.0.0.1:{server.server_address[1]}/x", timeout=0.5)
        assert time.monotonic() - started < 2.0
    finally:
        server.shutdown()


def test_requests_that_arrive_between_reads_are_decided_while_waiting(endpoint):
    fake = endpoint([ready(1)], late_requests=["https://example.com/late"])
    browser_read_status = browser_read.scoped_read(ENTRY, deadline=6.0, poll=0.2)
    assert browser_read_status["data"]["visible_chats"] == 1
    assert ("Fetch.failRequest", "late0") in fake.decisions


def test_a_malformed_message_from_the_browser_is_a_typed_failure(endpoint):
    endpoint([loading()], garbage=True)
    assert error_code(read) == "browser_read_failed"


def test_a_malformed_message_while_waiting_is_a_typed_failure():
    class Page:
        class socket:
            until = 0
            receive = staticmethod(lambda: "not json")
    page_ = browser_read._Page.__new__(browser_read._Page)
    page_.socket = Page.socket
    with pytest.raises(browser_read.OperationError) as caught:
        page_.pump(1.0, time.monotonic() + 1.0)
    assert caught.value.code == "browser_unavailable"


def test_an_unconfirmed_close_stops_the_load_and_blanks_the_tab_before_the_socket_drops(endpoint):
    fake = endpoint([ready(1)], close_failures=999)
    assert error_code(lambda: read(deadline=3.0)) == "browser_unavailable"
    assert "Page.stopLoading" in fake.methods
    assert fake.navigated[-1] == "about:blank"
    assert fake.decisions[-1][0] == "Fetch.continueRequest"     # blanking the tab is not refused as an external navigation
    assert fake.methods.index("Page.stopLoading") > fake.methods.index("Runtime.evaluate")


def test_a_confirmed_close_does_not_blank_the_tab(endpoint):
    fake = endpoint([ready(1)])
    read()
    assert "Page.stopLoading" not in fake.methods


def test_the_close_failure_is_reported_even_when_called_from_inside_an_except(endpoint):
    endpoint([ready(1)], close_failures=999)

    def from_a_handler():
        try:
            raise ValueError("an outer error already being handled")
        except ValueError:
            return read(deadline=2.0)

    assert error_code(from_a_handler) == "browser_unavailable"


def test_a_write_to_a_peer_that_stops_reading_is_cut_at_the_deadline():
    left, right = socket.socketpair()
    left.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
    right.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    try:
        ws = browser_read._Socket.__new__(browser_read._Socket)
        ws.sock, ws.until = left, time.monotonic() + 0.3
        started = time.monotonic()
        with pytest.raises(socket.timeout):
            ws.send("x" * 5_000_000)
        assert time.monotonic() - started < 2.0
    finally:
        left.close()
        right.close()


# --- host, port and profile are resolved like ensure_browser.sh does (#153) -----------------

def with_root(tmp_path, env_text):
    root = tmp_path / "ws"
    root.mkdir(exist_ok=True)
    (root / ".env").write_text(env_text, encoding="utf-8")
    return dict(ENTRY, root=root)


def test_the_port_set_only_in_the_workspace_env_is_the_one_used(endpoint, monkeypatch, tmp_path):
    fake = endpoint([ready(2)])
    monkeypatch.setenv("SOLAR_BROWSER_DEBUG_PORT", "9")          # the process says one thing...
    entry = with_root(tmp_path, f"SOLAR_BROWSER_DEBUG_PORT={fake.port}\n")   # ...the .env, which the script sources, another
    assert browser_read.scoped_read(entry, deadline=3.0, poll=0)["data"]["visible_chats"] == 2


def test_the_lock_follows_the_profile_from_the_env(endpoint, tmp_path):
    endpoint([ready(1)])
    entry = with_root(tmp_path, f'export SOLAR_BROWSER_PROFILE_DIR="{tmp_path}/from-env"\n')
    browser_read.scoped_read(entry, deadline=3.0, poll=0)
    assert (tmp_path / "from-env.read.lock").exists()


@pytest.mark.parametrize("text,expected", [
    ("SOLAR_BROWSER_DEBUG_PORT=9333\n", "9333"),
    ("export SOLAR_BROWSER_DEBUG_PORT=9333  # why\n", "9333"),
    ('SOLAR_BROWSER_DEBUG_PORT="9333"\n', "9333"),
    ("SOLAR_BROWSER_DEBUG_PORT='9333'\n", "9333"),
    ("SOLAR_BROWSER_DEBUG_PORT=1\nSOLAR_BROWSER_DEBUG_PORT=9333\n", "9333"),   # the later line wins
    ("SOLAR_BROWSER_DEBUG_PORT=\n", "9222"),                                    # empty falls to the default
    ("# SOLAR_BROWSER_DEBUG_PORT=9333\n", "9222"),
    ("SOLAR_BROWSER_DEBUG_PORT_OTHER=9333\n", "9222"),
    ("", "9222"),
])
def test_the_env_rule_matches_the_script(tmp_path, monkeypatch, text, expected):
    monkeypatch.delenv("SOLAR_BROWSER_DEBUG_PORT", raising=False)
    root = tmp_path / "ws"
    root.mkdir()
    (root / ".env").write_text(text, encoding="utf-8")
    assert browser_read._settings(root)["SOLAR_BROWSER_DEBUG_PORT"] == expected


def test_an_empty_value_in_the_env_beats_the_process_environment_like_in_the_script(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLAR_BROWSER_DEBUG_PORT", "9333")
    root = tmp_path / "ws"
    root.mkdir()
    (root / ".env").write_text("SOLAR_BROWSER_DEBUG_PORT=\n", encoding="utf-8")
    assert browser_read._settings(root)["SOLAR_BROWSER_DEBUG_PORT"] == "9222"


def test_without_an_env_the_process_environment_and_the_defaults_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("SOLAR_BROWSER_DEBUG_PORT", "9444")
    monkeypatch.delenv("SOLAR_BROWSER_DEBUG_HOST", raising=False)
    got = browser_read._settings(tmp_path)          # no .env there
    assert got["SOLAR_BROWSER_DEBUG_PORT"] == "9444" and got["SOLAR_BROWSER_DEBUG_HOST"] == "127.0.0.1"


@pytest.mark.parametrize("value", ["$OTHER", "`id`", '"a$b"', "a b", "9;rm", "'unterminated", "\\x"])
def test_a_setting_that_is_not_plain_text_is_refused_without_echoing_the_file(tmp_path, value):
    root = tmp_path / "ws"
    root.mkdir()
    (root / ".env").write_text(f"API_TOKEN=supersecret-token\nSOLAR_BROWSER_DEBUG_PORT={value}\n", encoding="utf-8")
    with pytest.raises(browser_read.OperationError) as caught:
        browser_read._settings(root)
    assert caught.value.code == "browser_unavailable"
    assert "supersecret" not in str(caught.value) and value not in str(caught.value)


def test_other_secrets_in_the_env_are_never_read_into_the_settings(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / ".env").write_text("API_TOKEN=supersecret-token\nSOLAR_BROWSER_DEBUG_PORT=9333\n", encoding="utf-8")
    assert "supersecret-token" not in json.dumps(browser_read._settings(root))
    assert set(browser_read._settings(root)) == set(browser_read._SETTING_KEYS)


def test_the_browser_script_gets_the_validated_values_and_is_told_to_skip_the_env(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **options):
        seen.update(options)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(browser_read.subprocess, "run", fake_run)
    settings = {"SOLAR_BROWSER_DEBUG_HOST": "127.0.0.1", "SOLAR_BROWSER_DEBUG_PORT": "9333",
                "SOLAR_BROWSER_PROFILE_DIR": "/tmp/x"}
    assert browser_read._ensure("--start", 5.0, tmp_path, settings)
    assert seen["cwd"] == str(tmp_path)
    assert seen["env"]["SOLAR_BROWSER_SKIP_DOTENV"] == "1" and seen["env"]["SOLAR_BROWSER_DEBUG_PORT"] == "9333"


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_a_command_in_the_env_never_runs_when_the_browser_is_started_or_stopped(tmp_path, monkeypatch):
    """The real script, from a workspace whose .env holds a valid setting and a sentinel command."""
    root = tmp_path / "ws"
    (root / ".solar").mkdir(parents=True)                 # the script refuses to run outside a Solar workspace
    (root / "sun").mkdir()
    (root / ".solar" / "settings.json").write_text('{"version": "fixture"}\n', encoding="utf-8")
    sentinel = tmp_path / "ran-from-env"
    (root / ".env").write_text(f"SOLAR_BROWSER_DEBUG_PORT=9333\ntouch {sentinel}\n", encoding="utf-8")
    settings = {"SOLAR_BROWSER_DEBUG_HOST": "127.0.0.1", "SOLAR_BROWSER_DEBUG_PORT": "39333",
                "SOLAR_BROWSER_PROFILE_DIR": str(tmp_path / "profile")}
    monkeypatch.setenv("SOLAR_BROWSER_LOG_PATH", str(tmp_path / "browser.log"))
    monkeypatch.setenv("SOLAR_WORKSPACE", str(root))      # CI exports its own checkout; the script must run here
    browser_read._ensure("--stop", 20.0, root, settings)
    assert not sentinel.exists()
    # and the control: the very same call without the skip does execute the file
    subprocess.run(["bash", str(browser_read._SCRIPTS / "ensure_browser.sh"), "--stop"], cwd=root,
                   env={**os.environ, **settings}, capture_output=True, timeout=30)
    assert sentinel.exists()


@pytest.mark.serial  # Keep real Chrome tests separate from parallel pytest workers.
@pytest.mark.skipif(not CHROME, reason="Chrome not installed")
def test_quiesce_keeps_a_paused_foreign_request_from_leaving_when_the_socket_drops(tmp_path):
    """Real Chrome: a request paused by the interception is cancelled by `_quiesce`, not released.

    Dropping the debugging socket with a request still paused lets Chrome send it (checked by hand
    while writing this test), so `_quiesce` must have cancelled it before the socket goes.
    """
    hits = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, daemon=True).start()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    chrome = subprocess.Popen([CHROME, "--headless", "--no-first-run", f"--user-data-dir={tmp_path/'u'}",
                               f"--remote-debugging-port={port}", "about:blank"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        endpoint = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(f"{endpoint}/json/version", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.skip("Chrome did not open its debugging port")
        tab = json.load(urllib.request.urlopen(
            urllib.request.Request(f"{endpoint}/json/new?about:blank", method="PUT"), timeout=10))
        sock = browser_read._Socket(tab["webSocketDebuggerUrl"], 10)
        page = browser_read._Page(sock, "https://allowed.example.test")
        page.call("Fetch.enable", {"patterns": [{"resourceType": "Document"}]}, until=time.monotonic() + 10)
        secret = f"http://127.0.0.1:{target.server_address[1]}/secret"
        page._notify("Page.navigate", {"url": secret})
        paused, end = False, time.monotonic() + 10
        while not paused and time.monotonic() < end:
            sock.until = end
            message = json.loads(sock.receive())
            if message.get("method") != "Fetch.requestPaused":
                continue
            if message["params"]["request"]["url"] == secret:
                paused = True                         # left undecided on purpose
            else:
                page._event(message)                  # about:blank continues, anything else is refused
        assert paused and hits == []                  # held, not decided
        browser_read._quiesce(page, time.monotonic() + 3)
        sock.sock.close()                             # the interception ends here
        time.sleep(2)
        assert hits == []
    finally:
        chrome.terminate()
        chrome.wait(timeout=10)
        target.shutdown()
