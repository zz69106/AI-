"""S1 真入口：脱敏真实帧 → SessionEvent → gateway → 台账/任务/被动回复。"""

from __future__ import annotations

import asyncio

from app.gateway.wecom_reply import AibotReplySink
from tests.skeleton_support import make_app
from tests.wecom_support import FakeAibotClient, load_frame, make_ingress


def _counts(app) -> tuple[int, int]:
    with app.db.transaction() as tx:
        tasks = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
        ledger = tx.execute("SELECT COUNT(*) AS c FROM msg_ledger").fetchone()["c"]
    return tasks, ledger


def test_group_fixture_goes_through_gateway_and_replies_once(tmp_path):
    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    client = FakeAibotClient()
    ingress = make_ingress(app, sink, client)
    try:
        result = asyncio.run(ingress.process_frame(load_frame("group_text.json")))

        assert result is not None
        assert result.accepted is True
        assert result.task_id
        assert len(client.replies) == 1
        assert client.replies[0]["finish"] is True
        assert client.replies[0]["stream_id"].startswith("stream-")
        assert "主体待定" in client.replies[0]["content"]

        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "FIXTURE_MSG_GROUP_0001=")
            task = app.tasks.load(tx, result.task_id)
            envelope = app.tasks.envelope_of(tx, result.task_id)

        assert ledger["chat_id"] == "FIXTURE_CHAT_GROUP_0001"
        assert ledger["chat_type"] == "group"
        assert ledger["user_id"] == "FIXTURE_USER_ZHANGSAN"
        assert ledger["decision"] == "accepted"
        assert ledger["reply_state"] == "sent"
        assert task["state"] == "NEED_ORG"
        assert envelope["chat_id"] == "FIXTURE_CHAT_GROUP_0001"
        assert envelope["chat_type"] == "group"
        assert envelope["initiator_user_id"] == "FIXTURE_USER_ZHANGSAN"
        assert task["event_id"] == "FIXTURE_MSG_GROUP_0001="
    finally:
        app.close()


def test_registered_message_handler_dispatches_group_frame(tmp_path):
    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    client = FakeAibotClient()
    ingress = make_ingress(app, sink, client)
    try:
        ingress.register_handlers()
        asyncio.run(client.handlers["message"](load_frame("group_text.json")))

        tasks, ledger = _counts(app)
        assert (tasks, ledger) == (1, 1)
        assert len(client.replies) == 1
    finally:
        app.close()


def test_duplicate_msgid_is_processed_only_once(tmp_path):
    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    client = FakeAibotClient()
    ingress = make_ingress(app, sink, client)
    try:
        frame = load_frame("group_text.json")
        first = asyncio.run(ingress.process_frame(frame))
        second = asyncio.run(ingress.process_frame(frame))

        assert first.accepted is True and first.task_id
        assert second.duplicate is True and second.task_id is None
        assert _counts(app) == (1, 1)
        assert len(client.replies) == 1
    finally:
        app.close()


def test_single_chat_empty_chatid_is_parsed_not_rejected(tmp_path):
    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    client = FakeAibotClient()
    ingress = make_ingress(app, sink, client)
    try:
        result = asyncio.run(ingress.process_frame(load_frame("single_text.json")))

        # S8：单聊不再一律 GW-001；空 chatid 是正常协议形态，消息进入解析。
        # 该用户没有单聊主体绑定，所以被 CHAT_BIND_NONE 明确拦下（不是身份缺项）。
        assert result.accepted is False
        assert result.error_code == "CHAT_BIND_NONE"
        assert _counts(app) == (0, 1)
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "FIXTURE_MSG_SINGLE_0001=")
        assert ledger["chat_id"] == ""
        assert ledger["chat_type"] == "single"
        assert ledger["lane"] == "transaction"
        assert ledger["decision"] == "rejected"
        assert ledger["decision_code"] == "CHAT_BIND_NONE"
        assert ledger["idempotency_key"].startswith("ww-test-corp:FIXTURE_USER_LISI:")
        assert len(client.replies) == 1
        assert client.replies[0]["content"] == (
            "你还没有绑定开票主体。请打开本机看板，"
            "在「会话绑定」里为你勾选可用的开票主体。"
        )
    finally:
        app.close()


def test_duplicate_single_chat_msgid_replies_only_once(tmp_path):
    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    client = FakeAibotClient()
    ingress = make_ingress(app, sink, client)
    try:
        frame = load_frame("single_text.json")
        asyncio.run(ingress.process_frame(frame))
        second = asyncio.run(ingress.process_frame(frame))

        assert second.duplicate is True
        assert _counts(app) == (0, 1)
        assert len(client.replies) == 1
    finally:
        app.close()


def test_enter_chat_event_is_recorded_but_not_replied(tmp_path):
    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    client = FakeAibotClient()
    ingress = make_ingress(app, sink, client)
    try:
        result = asyncio.run(ingress.process_frame(load_frame("enter_chat_event.json")))

        assert result.accepted is False
        assert result.error_code == "SESSION_MSG_TYPE_REJECTED"
        assert _counts(app) == (0, 1)
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "FIXTURE_MSG_ENTER_0001=")
        assert ledger["msg_type"] == "event"
        assert ledger["chat_id"] == ""
        assert ledger["chat_type"] == "single"
        assert ledger["decision"] == "rejected"
        assert ledger["reply_state"] == "skipped"
        assert client.replies == []
    finally:
        app.close()


def test_group_without_chatid_is_rejected_explicitly(tmp_path):
    sink = AibotReplySink()
    app = make_app(tmp_path, sink=sink)
    client = FakeAibotClient()
    ingress = make_ingress(app, sink, client)
    try:
        frame = load_frame("group_text.json")
        frame["body"].pop("chatid")

        result = asyncio.run(ingress.process_frame(frame))

        assert result.accepted is False
        assert result.error_code == "SESSION_GROUP_CHAT_ID_MISSING"
        assert _counts(app) == (0, 1)
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "FIXTURE_MSG_GROUP_0001=")
        assert ledger["chat_id"] == ""
        assert ledger["chat_type"] == "group"
        assert ledger["decision_code"] == "SESSION_GROUP_CHAT_ID_MISSING"
    finally:
        app.close()
