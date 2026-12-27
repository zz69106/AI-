"""重连策略、单实例锁、Secret 擦除与凭据 ref。"""

from __future__ import annotations

import asyncio
import io
import logging

import pytest

from app.config.secrets import EnvSecretProvider
from app.errors import AppError
from app.gateway.wecom_ingress import (
    RECONNECT_MAX_ATTEMPTS,
    SingleInstanceLock,
    WeComAibotIngress,
    reconnect_delay_ms,
)
from app.gateway.wecom_reply import AibotReplySink
from tests.skeleton_support import make_app
from tests.wecom_support import FakeAibotClient, load_frame, make_ingress


def _logger_with_stream(name: str) -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    base = logging.getLogger(name)
    base.handlers.clear()
    base.addHandler(logging.StreamHandler(stream))
    base.setLevel(logging.DEBUG)
    base.propagate = False
    return base, stream


def test_reconnect_delay_is_exponential_and_capped():
    assert [reconnect_delay_ms(n) for n in range(1, 7)] == [
        1000,
        2000,
        4000,
        8000,
        16000,
        30000,
    ]
    assert RECONNECT_MAX_ATTEMPTS == -1


def test_client_options_resolve_ref_without_plaintext_config(tmp_path):
    app = make_app(tmp_path)
    sink = AibotReplySink()
    provider = EnvSecretProvider({"INVOICE_SECRET_WECOM_SECRET": "unit-test-secret"})
    ingress = WeComAibotIngress(
        gateway=app.gateway,
        sink=sink,
        settings=app.settings,
        provider=provider,
        clock=app.clock,
        client=FakeAibotClient(),
    )
    try:
        options = ingress._client_options()

        assert options["secret"] == "unit-test-secret"
        assert options["bot_id"] == app.settings.agent_id
        assert options["reconnect_interval"] == 1000
        assert options["max_reconnect_attempts"] == -1
        assert options["heartbeat_interval"] == 30000
        assert options["ws_url"] == "wss://openws.work.weixin.qq.com"
        assert options["logger"] is ingress.log
    finally:
        app.close()


def test_missing_secret_provider_reports_ref_only(tmp_path):
    app = make_app(tmp_path)
    sink = AibotReplySink()
    ingress = WeComAibotIngress(
        gateway=app.gateway,
        sink=sink,
        settings=app.settings,
        provider=None,
        clock=app.clock,
        client=FakeAibotClient(),
    )
    try:
        with pytest.raises(AppError) as excinfo:
            ingress._client_options()
        assert excinfo.value.code == "CFG-5001"
        assert "wecom.secret" in str(excinfo.value)
    finally:
        app.close()


def test_safe_logger_never_emits_secret():
    base, stream = _logger_with_stream("test.wecom.safe_logger")
    try:
        from app.gateway.wecom_ingress import SafeLogger

        safe = SafeLogger(base, secret="unit-test-secret")
        safe.info("secret=%s", "unit-test-secret")
        safe.error("auth failed: unit-test-secret")
        output = stream.getvalue()
        assert "unit-test-secret" not in output
        assert "***" in output
    finally:
        base.handlers.clear()


def test_auth_failure_stops_and_error_log_is_scrubbed(tmp_path):
    app = make_app(tmp_path)
    base, stream = _logger_with_stream("test.wecom.auth_failure")
    client = FakeAibotClient()
    stopped: list[bool] = []
    sink = AibotReplySink()
    ingress = WeComAibotIngress(
        gateway=app.gateway,
        sink=sink,
        settings=app.settings,
        provider=EnvSecretProvider({"INVOICE_SECRET_WECOM_SECRET": "unit-test-secret"}),
        clock=app.clock,
        logger=base,
        client=client,
        stop_callback=lambda: stopped.append(True),
    )
    try:
        ingress.log.set_secret("unit-test-secret")
        ingress._on_error(Exception("Authentication failed: unit-test-secret"))

        assert client.disconnected is True
        assert stopped == [True]
        assert "unit-test-secret" not in stream.getvalue()
        assert "***" in stream.getvalue()
    finally:
        base.handlers.clear()
        app.close()


def test_reply_channel_error_log_is_scrubbed(tmp_path):
    class ExplodingClient(FakeAibotClient):
        async def reply_stream(self, frame, stream_id, content, finish=False, **kwargs):
            raise RuntimeError("send failed: unit-test-secret")

    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    base, stream = _logger_with_stream("test.wecom.reply_error")
    ingress = make_ingress(app, sink, ExplodingClient(), logger=base)
    try:
        ingress.log.set_secret("unit-test-secret")
        result = asyncio.run(ingress.process_frame(load_frame("group_text.json")))

        assert result.accepted is True
        assert "unit-test-secret" not in stream.getvalue()
        assert "***" in stream.getvalue()
    finally:
        base.handlers.clear()
        app.close()


def test_reconnecting_logs_attempt_and_backoff(tmp_path):
    app = make_app(tmp_path)
    base, stream = _logger_with_stream("test.wecom.reconnecting")
    sink = AibotReplySink()
    ingress = make_ingress(app, sink, FakeAibotClient(), logger=base)
    try:
        ingress._on_reconnecting(3)
        output = stream.getvalue()
        assert "第 3 次重连" in output
        assert "4000ms" in output
    finally:
        base.handlers.clear()
        app.close()


def test_disconnected_event_stops_reconnect_to_avoid_kick_loop(tmp_path):
    app = make_app(tmp_path)
    base, stream = _logger_with_stream("test.wecom.disconnected_event")
    client = FakeAibotClient()
    stopped: list[bool] = []
    sink = AibotReplySink()
    ingress = make_ingress(
        app,
        sink,
        client,
        logger=base,
        stop_callback=lambda: stopped.append(True),
    )
    try:
        ingress.register_handlers()
        frame = load_frame("enter_chat_event.json")
        frame["body"]["event"] = {"eventtype": "disconnected_event"}

        asyncio.run(client.handlers["event.disconnected_event"](frame))

        assert client.disconnected is True
        assert stopped == [True]
        assert "disconnected_event" in stream.getvalue()
    finally:
        base.handlers.clear()
        app.close()


def test_single_instance_lock_rejects_second_holder(tmp_path):
    path = tmp_path / "wecom-ingress.lock"
    first = SingleInstanceLock(path)
    first.acquire()
    try:
        with pytest.raises(AppError) as excinfo:
            SingleInstanceLock(path).acquire()
        assert excinfo.value.code == "INGRESS_ALREADY_RUNNING"
    finally:
        first.release()

    third = SingleInstanceLock(path)
    third.acquire()
    third.release()
