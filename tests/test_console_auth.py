"""看板认证：未认证拒绝、口令换 cookie、一次性、失败退避、日志不含口令。"""

from __future__ import annotations

import logging

import pytest

from app.console.auth import LoginThrottle, SessionStore
from app.console.server import ConsoleServer, normalize_host
from app.errors import AppError
from tests.console_support import TOKEN, Client, start_console
from tests.skeleton_support import make_app


def test_unauthenticated_requests_are_rejected(tmp_path):
    app = make_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        status, _, payload = client.get("/api/board")
        assert status == 401
        assert payload["error"]["code"] == "CONSOLE_UNAUTHORIZED"

        status, _, payload = client.post("/api/actions/resend_pdf", {"task_id": "t-1"})
        assert status == 401
        assert payload["error"]["code"] == "CONSOLE_UNAUTHORIZED"

        status, _, payload = client.get("/api/tasks")
        assert status == 401

        # 首页与登录探针本身是公开的
        status, _, _ = client.get("/api/session")
        assert status == 200
        status, _, body = client.call("/")
        assert status == 200 and b"<html" in body.lower()
    finally:
        server.stop()
        app.close()


def test_token_exchange_sets_strict_httponly_cookie(tmp_path):
    app = make_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        status, headers = client.login(TOKEN)
        assert status == 200
        cookie = headers["Set-Cookie"]
        assert cookie.startswith("invoice_console_session=")
        assert "HttpOnly" in cookie
        assert "SameSite=Strict" in cookie
        assert "Path=/" in cookie

        status, _, payload = client.get("/api/board")
        assert status == 200
        assert payload["states"]

        status, _, payload = client.get("/api/session")
        assert status == 200 and payload["authenticated"] is True
    finally:
        server.stop()
        app.close()


def test_wrong_token_rejected_and_token_is_single_use(tmp_path):
    app = make_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        status, _, payload = client.json("/api/session", method="POST", body={"token": "wrong-token"})
        assert status == 401
        assert payload["error"]["code"] == "CONSOLE_AUTH_FAILED"

        status, _ = client.login(TOKEN)
        assert status == 200

        # 一次性口令：成功兑换后不可再次使用
        other = Client(server)
        status, _, payload = other.json("/api/session", method="POST", body={"token": TOKEN})
        assert status == 401
        assert payload["error"]["code"] == "CONSOLE_AUTH_FAILED"
    finally:
        server.stop()
        app.close()


def test_forged_cookie_is_rejected(tmp_path):
    app = make_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        status, _, payload = client.get("/api/board", cookie="invoice_console_session=forged.signature")
        assert status == 401
        assert payload["error"]["code"] == "CONSOLE_UNAUTHORIZED"
    finally:
        server.stop()
        app.close()


def test_login_backoff_blocks_repeated_guessing(tmp_path):
    app = make_app(tmp_path)
    now = [1000.0]
    throttle = LoginThrottle(now=lambda: now[0], base_delay=1.0, max_delay=8.0)
    server = start_console(app, throttle=throttle)
    try:
        client = Client(server)
        status, headers, payload = client.json("/api/session", method="POST", body={"token": "bad-1"})
        assert status == 401
        assert headers.get("Retry-After") == "1"

        # 退避期内直接 429，不进入口令比较
        status, headers, payload = client.json("/api/session", method="POST", body={"token": TOKEN})
        assert status == 429
        assert payload["error"]["code"] == "CONSOLE_THROTTLED"
        assert int(headers.get("Retry-After")) >= 1

        now[0] += 2.0
        status, _, _ = client.json("/api/session", method="POST", body={"token": "bad-2"})
        assert status == 401

        status, _, _ = client.json("/api/session", method="POST", body={"token": TOKEN})
        assert status == 429
        assert throttle.failures("127.0.0.1") == 2

        # 退避结束后可以正常换 cookie
        now[0] += 5.0
        status, _ = client.login(TOKEN)
        assert status == 200
        assert throttle.failures("127.0.0.1") == 0
    finally:
        server.stop()
        app.close()


def test_server_refuses_non_loopback_bind(tmp_path):
    app = make_app(tmp_path)
    server = ConsoleServer(settings=app.settings, token=TOKEN)
    try:
        with pytest.raises(AppError) as excinfo:
            server.bind("0.0.0.0", 0)
        assert excinfo.value.code == "CONSOLE_HOST_FORBIDDEN"

        with pytest.raises(AppError):
            normalize_host("::")
        assert normalize_host("localhost") == "127.0.0.1"
    finally:
        app.close()


def test_session_store_expires_and_slides():
    now = [0.0]
    store = SessionStore(ttl_seconds=10, now=lambda: now[0])
    value = store.issue()
    assert store.validate(value) is True
    now[0] = 9.0
    assert store.validate(value) is True          # 滑动续期
    now[0] = 18.0
    assert store.validate(value) is True
    now[0] = 40.0
    assert store.validate(value) is False
    assert store.validate("garbage") is False


def test_logs_never_contain_token_or_cookie(tmp_path, caplog):
    app = make_app(tmp_path)
    server = start_console(app)
    try:
        caplog.set_level(logging.DEBUG, logger="app.console")
        client = Client(server)
        client.json("/api/session", method="POST", body={"token": "definitely-wrong"})
        status, headers = client.login(TOKEN)
        assert status == 200
        cookie_value = headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        client.get("/api/board")
        client.get("/api/health")
        client.post("/api/actions/resend_pdf", {"task_id": "no-such-task"})

        text = caplog.text
        assert text, "应至少记录到请求日志"
        assert TOKEN not in text
        assert cookie_value not in text
        assert "definitely-wrong" not in text
        assert "console login failed" in text
    finally:
        server.stop()
        app.close()
