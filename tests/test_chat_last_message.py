"""会话最近消息（``chat_last_message``）：闲聊可见、截断、打码、只留最新一条、展示优先级。

真机背景：``msg_ledger`` 对闲聊 / 被拒消息只存摘要不存正文（D-17），看板「最近消息」
显示「（暂无消息）」，用户「往群里发单位名认群」的用法失效。本文件覆盖为此新增的
极简缓存表，以及它与会话别名（``chat_alias``）同时存在时的展示优先级。

边界（与实现、文档一致）：

* 不是审计：不写 ``audit_event``；
* 不进模型上下文，不参与业务决策；
* 每会话只留最新一条，历史不保留；
* 正文先打码（疑似税号 / 手机号 / 身份证）再截断到 40 字。
"""

from __future__ import annotations

import contextlib

import pytest

from app.clock import iso
from app.console.reader import session_label
from app.errors import AppError
from app.security.redact import mask_sensitive
from app.storage.repo_last_message import ChatLastMessageRepo
from tests.console_support import Client, start_console
from tests.skeleton_support import frame, make_app

T0 = "2026-12-27T05:40:00.000+00:00"
T1 = "2026-12-27T05:50:00.000+00:00"
T2 = "2026-12-27T05:59:00.000+00:00"


def _message(app, text: str, *, msgid: str, at: str = T2, **kwargs):
    raw = frame(text, msgid=msgid, **kwargs)
    # 真机回调没有群名 / 成员名：去掉演示字段，才能覆盖「最近消息推断」分支。
    raw.pop("chatname", None)
    raw.pop("username", None)
    raw["received_at"] = at
    return app.gateway.ingest(raw)


def _rows(app) -> list[dict]:
    with app.db.transaction() as tx:
        return [
            dict(row)
            for row in tx.execute("SELECT * FROM chat_last_message ORDER BY id")
        ]


def _only_row(app) -> dict:
    rows = _rows(app)
    assert len(rows) == 1, rows
    return rows[0]


def _session(payload, chat_type: str, key: str | None = None):
    for item in payload["sessions"]:
        if item["chat_type"] == chat_type and (key is None or item["session_key"] == key):
            return item
    raise AssertionError(f"没有 {chat_type} 会话：{payload['sessions']}")


@contextlib.contextmanager
def _console(app):
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        yield client
    finally:
        server.stop()


# --- 1. 所有入站消息都进表（含闲聊 / 被拒 / 事件）--------------------------


def test_chat_lane_message_is_visible_in_last_message(tmp_path):
    """闲聊车道台账不存正文（D-17），但最近消息表必须有，看板不再显示「暂无消息」。"""
    app = make_app(tmp_path)
    try:
        result = _message(app, "昌邑德勤", msgid="lm-chat-1")
        assert result.lane == "chat"

        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "lm-chat-1")
        # 台账仍然是「不存正文」：这是既有边界，不因最近消息表而改变。
        assert ledger["lane"] == "chat"
        assert ledger["text"] is None

        row = _only_row(app)
        assert row["chat_type"] == "group"
        assert row["chat_id"] == "chat-1"
        assert row["msg_type"] == "text"
        assert row["text"] == "昌邑德勤"
        assert row["truncated"] == 0

        with _console(app) as client:
            status, _, payload = client.get("/api/chat-bindings")
        assert status == 200
        group = _session(payload, "group")
        assert group["last_message"]["preview"] == "昌邑德勤"
        assert group["last_message"]["is_text"] is True
        # 没有别名时，短消息同时作为「认群」提示。
        assert group["name"] == "昌邑德勤"
        assert group["name_source"] == "last_message"
    finally:
        app.close()


def test_rejected_message_also_updates_last_message(tmp_path):
    """被入站守卫拒收的消息（如 corpid 不符）也要更新最近消息。"""
    app = make_app(tmp_path)
    try:
        raw = frame("昌邑德勤", msgid="lm-rejected")
        raw["corpid"] = "ww-other-corp"
        raw["received_at"] = T2
        result = app.gateway.ingest(raw)
        assert result.accepted is False

        row = _only_row(app)
        assert row["text"] == "昌邑德勤"
        assert row["chat_id"] == "chat-1"
    finally:
        app.close()


def test_event_message_also_updates_last_message(tmp_path):
    """enter_chat 等事件（单聊、无 chatid）也要落最近消息；正文为空、类型为事件。"""
    app = make_app(tmp_path)
    try:
        raw = frame("", msgid="lm-event", chattype="single", msgtype="event")
        raw["received_at"] = T2
        app.gateway.ingest(raw)

        row = _only_row(app)
        assert row["chat_type"] == "single"
        assert row["user_id"] == "zhangsan"
        assert row["msg_type"] == "event"
        assert row["text"] == ""

        with _console(app) as client:
            _, _, payload = client.get("/api/chat-bindings")
        single = _session(payload, "single")
        assert single["last_message"]["preview"] == "事件"
        assert single["last_message"]["is_text"] is False
    finally:
        app.close()


def test_missing_session_key_is_skipped_without_breaking_ingest(tmp_path):
    """群聊缺 chatid 的消息无法归属会话：主链路照常拒收，最近消息表不写坏行。"""
    app = make_app(tmp_path)
    try:
        raw = frame("没有群 id", msgid="lm-no-chat")
        raw["chatid"] = ""
        raw["received_at"] = T2
        result = app.gateway.ingest(raw)
        assert result.accepted is False
        assert _rows(app) == []
    finally:
        app.close()


# --- 2. 截断与打码 -----------------------------------------------------------


def test_text_is_truncated_to_40_chars_before_storage(tmp_path):
    app = make_app(tmp_path)
    try:
        _message(app, "单" * 41, msgid="lm-long")
        row = _only_row(app)
        assert len(row["text"]) == 40
        assert row["text"] == "单" * 40
        assert row["truncated"] == 1

        with _console(app) as client:
            _, _, payload = client.get("/api/chat-bindings")
        last = _session(payload, "group")["last_message"]
        assert last["preview"] == "单" * 40 + "…"
        assert last["truncated"] is True
    finally:
        app.close()


def test_exactly_40_chars_is_not_marked_truncated(tmp_path):
    app = make_app(tmp_path)
    try:
        _message(app, "字" * 40, msgid="lm-exact")
        row = _only_row(app)
        assert len(row["text"]) == 40
        assert row["truncated"] == 0

        with _console(app) as client:
            _, _, payload = client.get("/api/chat-bindings")
        last = _session(payload, "group")["last_message"]
        assert last["preview"] == "字" * 40
        assert last["truncated"] is False
    finally:
        app.close()


def test_sensitive_content_is_masked_before_storage(tmp_path):
    """疑似税号 / 手机号 / 身份证不落明文；打码在有长度截断之前完成。"""
    app = make_app(tmp_path)
    try:
        _message(app, "联系人 13812345678", msgid="lm-phone")
        assert _only_row(app)["text"] == "联系人 138****5678"

        app2_dir = tmp_path / "tax"
        app2_dir.mkdir()
        app2 = make_app(app2_dir)
        try:
            _message(
                app2,
                "税号 91330100MA2TEST01X，身份证 110101199001011234",
                msgid="lm-sensitive",
            )
            stored = _only_row(app2)["text"]
            assert "91330100MA2TEST01X" not in stored
            assert "110101199001011234" not in stored
            assert "9133" in stored and "01X" in stored
            assert "1101" in stored and "*" in stored
        finally:
            app2.close()
    finally:
        app.close()


def test_mask_sensitive_covers_tax_phone_and_id_card():
    assert mask_sensitive("91330100MA2TEST01X") == "9133**********T01X"
    assert mask_sensitive("13812345678") == "138****5678"
    assert mask_sensitive("110101199001011234") == "1101**********1234"
    # 普通正文与已打码内容保持不变（幂等）。
    assert mask_sensitive("昌邑德勤") == "昌邑德勤"
    assert mask_sensitive("138****5678") == "138****5678"


# --- 3. 只保留最新一条 -------------------------------------------------------


def test_only_latest_message_is_kept(tmp_path):
    app = make_app(tmp_path)
    try:
        _message(app, "第一句", msgid="lm-h1", at=T0)
        _message(app, "第二句", msgid="lm-h2", at=T1)
        row = _only_row(app)
        assert row["text"] == "第二句"
        assert row["received_at"] == T1
        assert row["updated_at"] == iso(app.clock.now())
    finally:
        app.close()


def test_out_of_order_old_message_does_not_overwrite_newer(tmp_path):
    app = make_app(tmp_path)
    try:
        _message(app, "新消息", msgid="lm-new", at=T2)
        _message(app, "旧消息", msgid="lm-old", at=T1)
        row = _only_row(app)
        assert row["text"] == "新消息"
        assert row["received_at"] == T2
    finally:
        app.close()


def test_last_message_cache_is_not_an_audit_event(tmp_path):
    """写缓存不产生审计行：它不是审计，也不承担追溯职责。"""
    app = make_app(tmp_path)
    try:
        with app.db.transaction() as tx:
            before = tx.execute("SELECT COUNT(*) AS n FROM audit_event").fetchone()["n"]
            ChatLastMessageRepo().upsert(
                tx,
                tenant_id=app.settings.tenant_id,
                chat_type="group",
                chat_id="chat-audit",
                msg_type="text",
                text="不写审计",
                received_at=T2,
                now=iso(app.clock.now()),
            )
            after = tx.execute("SELECT COUNT(*) AS n FROM audit_event").fetchone()["n"]
        assert after == before
    finally:
        app.close()


# --- 4. reader：优先新表、回退台账 ------------------------------------------


def test_reader_prefers_new_table_and_falls_back_to_ledger(tmp_path):
    app = make_app(tmp_path)
    try:
        _message(app, "缓存里的正文", msgid="lm-prefer")
        with app.db.transaction() as tx:
            tx.execute(
                "UPDATE msg_ledger SET text = '台账里的正文' WHERE event_id = 'lm-prefer'"
            )

        with _console(app) as client:
            _, _, payload = client.get("/api/chat-bindings")
        assert _session(payload, "group")["last_message"]["preview"] == "缓存里的正文"

        # 删除新表行 → 回退 msg_ledger（旧数据 / 升级前库的行为）。
        with app.db.transaction() as tx:
            tx.execute("DELETE FROM chat_last_message")
        with _console(app) as client:
            _, _, payload = client.get("/api/chat-bindings")
        assert _session(payload, "group")["last_message"]["preview"] == "台账里的正文"
    finally:
        app.close()


# --- 5. 别名 > 最近消息推断 > 默认名 ----------------------------------------


def test_session_label_priority_alias_then_last_message_then_tail():
    assert session_label(
        "group", alias="杭州甲公司开票群", last_message_text="昌邑德勤", session_key="chat-abcdef"
    ) == {"name": "杭州甲公司开票群", "name_source": "alias"}
    assert session_label(
        "group", last_message_text="昌邑德勤", session_key="chat-abcdef"
    ) == {"name": "昌邑德勤", "name_source": "last_message"}
    assert session_label("group", last_message_text="单" * 21, session_key="chat-abcdef") == {
        "name": "未命名群 · 尾号 abcdef",
        "name_source": "fallback",
    }
    assert session_label("group", session_key="chat-abcdef") == {
        "name": "未命名群 · 尾号 abcdef",
        "name_source": "fallback",
    }


def test_alias_wins_over_last_message_in_console_and_preview_stays(tmp_path):
    app = make_app(tmp_path)
    try:
        _message(app, "昌邑德勤", msgid="lm-alias-both")
        with _console(app) as client:
            _, _, before = client.get("/api/chat-bindings")
            group = _session(before, "group")
            assert group["name"] == "昌邑德勤"
            assert group["name_source"] == "last_message"
            assert group["alias"] is None

            status, _, _ = client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "group", "chat_id": "chat-1", "alias": "昌邑德勤开票群"},
            )
            assert status == 200

            _, _, after = client.get("/api/chat-bindings")
        group = _session(after, "group")
        assert group["name"] == "昌邑德勤开票群"
        assert group["name_source"] == "alias"
        assert group["alias"] == "昌邑德勤开票群"
        # 别名只改显示名，最近消息列仍然是最新一条消息。
        assert group["last_message"]["preview"] == "昌邑德勤"
    finally:
        app.close()


def test_alias_clear_restores_last_message_hint(tmp_path):
    app = make_app(tmp_path)
    try:
        _message(app, "昌邑德勤", msgid="lm-alias-clear")
        with _console(app) as client:
            client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "group", "chat_id": "chat-1", "alias": "临时别名"},
            )
            client.post(
                "/api/chat-bindings/alias-clear",
                {"chat_type": "group", "chat_id": "chat-1"},
            )
            _, _, listing = client.get("/api/chat-bindings")
        group = _session(listing, "group")
        assert group["name"] == "昌邑德勤"
        assert group["name_source"] == "last_message"
        assert group["alias"] is None
    finally:
        app.close()


# --- 6. 校验：会话键口径与别名一致 ------------------------------------------


def test_repo_rejects_bad_target_like_binding_repo(tmp_path):
    app = make_app(tmp_path)
    try:
        repo = ChatLastMessageRepo()
        with app.db.transaction() as tx:
            with pytest.raises(AppError) as exc:
                repo.upsert(
                    tx,
                    tenant_id=app.settings.tenant_id,
                    chat_type="group",
                    chat_id="",
                    msg_type="text",
                    text="x",
                    received_at=T2,
                    now=T2,
                )
            assert exc.value.code == "CHAT_BIND_CHAT_ID_REQUIRED"
    finally:
        app.close()
