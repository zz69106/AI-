"""会话别名（``chat_alias``）：读写、展示优先级、改名审计。

真机背景（见 docs/S9-会话识别与别名.md）：企微智能机器人回调帧只有 ``chatid`` /
``chattype`` / ``from.userid``，**没有群名和成员名**，因此 ``msg_ledger.chat_name`` /
``user_name`` 恒为空，看板只能显示一串 chat_id。本文件覆盖为此引入的别名能力：

- 别名读写（同会话 upsert 一行、清除后删除）；
- 展示优先级：别名 > 台账名称（若某帧带上） > ``未命名群/单聊 · 尾号 XXXXXX``；
- 改名 / 清除都有审计，且审计里带改名前后值。
"""

from __future__ import annotations

import contextlib
import json

import pytest

from app.clock import iso
from app.console.reader import session_label, session_tail
from app.errors import AppError
from app.storage.repo_alias import ChatAliasRepo, normalize_alias
from tests.console_support import Client, start_console
from tests.skeleton_support import ORDER_TEXT, frame, make_app

# 真机反馈里的群 chat_id 形态（已脱敏：这是反馈原文里的会话标识，不含任何个人信息）
REAL_GROUP_CHAT_ID = "wryXoECAAAkatx1go713UDNv9BZQ5BS"
T0 = "2026-12-27T06:00:00.000+00:00"
T1 = "2026-12-27T06:05:00.000+00:00"
T2 = "2026-12-27T06:10:00.000+00:00"


def _ingest_without_names(
    app,
    *,
    msgid: str,
    chattype: str = "group",
    chatid: str | None = None,
    userid: str = "zhangsan",
) -> dict:
    """模拟**真实长连接帧**：没有 chatname / username 键。"""
    raw = frame(ORDER_TEXT, msgid=msgid, chattype=chattype)
    raw.pop("chatname", None)
    raw.pop("username", None)
    if chatid is not None:
        raw["chatid"] = chatid
    raw["userid"] = userid
    app.gateway.ingest(raw)
    return raw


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


def _audit_rows(app, action_prefix: str):
    with app.db.transaction() as tx:
        return [
            dict(row)
            for row in tx.execute(
                "SELECT action, outcome, actor, object_type, object_id, detail_json"
                " FROM audit_event WHERE action LIKE ? ORDER BY id",
                (f"{action_prefix}%",),
            )
        ]


# --- 1. 展示优先级（纯函数）-------------------------------------------------


def test_session_label_priority_alias_then_name_then_tail():
    tail = REAL_GROUP_CHAT_ID[-6:]
    assert session_tail(REAL_GROUP_CHAT_ID) == tail

    assert session_label(
        "group",
        alias="杭州甲公司开票群",
        chat_name="台账里的群名",
        session_key=REAL_GROUP_CHAT_ID,
    ) == {"name": "杭州甲公司开票群", "name_source": "alias"}

    assert session_label(
        "group", chat_name="台账里的群名", session_key=REAL_GROUP_CHAT_ID
    ) == {"name": "台账里的群名", "name_source": "chat_name"}

    assert session_label("group", session_key=REAL_GROUP_CHAT_ID) == {
        "name": f"未命名群 · 尾号 {tail}",
        "name_source": "fallback",
    }

    # 单聊：别名 > user_name > 未命名单聊 · 尾号 user_id 后 6 位
    assert session_label(
        "single", alias="李四", user_name="李四（台账）", session_key="lisi-userid"
    ) == {"name": "李四", "name_source": "alias"}
    assert session_label("single", user_name="李四（台账）", session_key="lisi-userid") == {
        "name": "李四（台账）",
        "name_source": "user_name",
    }
    assert session_label("single", session_key="lisi-userid") == {
        "name": "未命名单聊 · 尾号 userid",
        "name_source": "fallback",
    }


def test_normalize_alias_strips_controls_and_collapses_whitespace():
    assert normalize_alias("  杭州\t甲 公司\n开票群  ") == "杭州 甲 公司 开票群"
    with pytest.raises(AppError) as exc:
        normalize_alias("   ")
    assert exc.value.code == "CHAT_ALIAS_EMPTY"
    with pytest.raises(AppError) as exc:
        normalize_alias("名" * 61)
    assert exc.value.code == "CHAT_ALIAS_TOO_LONG"


# --- 2. 别名读写（仓储）------------------------------------------------------


def test_alias_repo_upsert_and_clear(tmp_path):
    app = make_app(tmp_path)
    try:
        repo = ChatAliasRepo()
        tenant = app.settings.tenant_id
        with app.db.transaction() as tx:
            first = repo.set(
                tx,
                tenant_id=tenant,
                chat_type="group",
                chat_id=REAL_GROUP_CHAT_ID,
                alias="  杭州 甲 公司 群 ",
                actor="ops-a",
                now=T0,
            )
        assert first["alias"] == "杭州 甲 公司 群"
        assert first["created_by"] == "ops-a"
        assert first["created_at"] == T0

        with app.db.transaction() as tx:
            second = repo.set(
                tx,
                tenant_id=tenant,
                chat_type="group",
                chat_id=REAL_GROUP_CHAT_ID,
                alias="杭州甲新群名",
                actor="ops-b",
                now=T1,
            )
            assert repo.all(tx, tenant) == {("group", REAL_GROUP_CHAT_ID): "杭州甲新群名"}
        # 同一会话只有一行：改名不新增，created_* 保留，updated_* 刷新
        assert second["id"] == first["id"]
        assert second["created_by"] == "ops-a"
        assert second["updated_by"] == "ops-b"
        assert second["updated_at"] == T1

        with app.db.transaction() as tx:
            assert repo.clear(
                tx, tenant_id=tenant, chat_type="group", chat_id=REAL_GROUP_CHAT_ID
            ) is True
            assert repo.get(
                tx, tenant, chat_type="group", chat_id=REAL_GROUP_CHAT_ID
            ) is None
            assert repo.clear(
                tx, tenant_id=tenant, chat_type="group", chat_id=REAL_GROUP_CHAT_ID
            ) is False
    finally:
        app.close()


# --- 3. 真机帧形状：chat_name / user_name 落库为空 --------------------------


def test_real_frame_shape_leaves_ledger_names_empty_and_shows_tail(tmp_path):
    app = make_app(tmp_path)
    try:
        raw = _ingest_without_names(
            app, msgid="alias-real-group", chattype="group", chatid=REAL_GROUP_CHAT_ID
        )
        _ingest_without_names(
            app, msgid="alias-real-single", chattype="single", userid="lisi-account"
        )
        with app.db.transaction() as tx:
            row = app.ledger.by_event(tx, raw["msgid"])
        # 映射链路没有名称字段可写：这正是看板显示 chat_id 的根因。
        assert row["chat_name"] is None
        assert row["user_name"] is None

        with _console(app) as client:
            status, _, payload = client.get("/api/chat-bindings")
        assert status == 200

        group = _session(payload, "group", REAL_GROUP_CHAT_ID)
        assert group["name"] == f"未命名群 · 尾号 {REAL_GROUP_CHAT_ID[-6:]}"
        assert group["name_source"] == "fallback"
        assert group["display_id"] == REAL_GROUP_CHAT_ID
        assert group["chat_id"] == REAL_GROUP_CHAT_ID

        single = _session(payload, "single", "lisi-account")
        assert single["name"] == "未命名单聊 · 尾号 ccount"  # lisi-account 后 6 位
        assert single["name_source"] == "fallback"
        assert single["display_id"] == "lisi-account"
    finally:
        app.close()


def test_name_from_one_frame_survives_later_unnamed_frame(tmp_path):
    """名称只在部分帧里出现时：能拿到就展示，后面的无名帧不把它抹掉。"""
    app = make_app(tmp_path)
    try:
        app.gateway.ingest(frame(ORDER_TEXT, msgid="alias-named-1"))
        _ingest_without_names(app, msgid="alias-unnamed-2")

        with _console(app) as client:
            _, _, payload = client.get("/api/chat-bindings")
        group = _session(payload, "group", "chat-1")
        assert group["name"] == "测试群"
        assert group["name_source"] == "chat_name"
    finally:
        app.close()


# --- 4. 改名 → 列表回显 → 恢复默认 ------------------------------------------


def test_rename_echoes_alias_then_clear_restores_tail(tmp_path):
    app = make_app(tmp_path)
    try:
        _ingest_without_names(
            app, msgid="alias-rename", chattype="group", chatid=REAL_GROUP_CHAT_ID
        )
        tail = REAL_GROUP_CHAT_ID[-6:]
        with _console(app) as client:
            status, _, payload = client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID, "alias": " 杭州甲公司开票群 "},
            )
            assert status == 200
            assert payload["result"]["alias"] == "杭州甲公司开票群"
            assert payload["result"]["alias_before"] is None

            _, _, listing = client.get("/api/chat-bindings")
            group = _session(listing, "group", REAL_GROUP_CHAT_ID)
            assert group["name"] == "杭州甲公司开票群"
            assert group["name_source"] == "alias"
            assert group["alias"] == "杭州甲公司开票群"
            assert group["display_id"] == REAL_GROUP_CHAT_ID

            # 再改一次：upsert，不新增行
            status, _, _ = client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID, "alias": "杭州甲新群名"},
            )
            assert status == 200
            _, _, listing = client.get("/api/chat-bindings")
            assert _session(listing, "group", REAL_GROUP_CHAT_ID)["name"] == "杭州甲新群名"

            status, _, payload = client.post(
                "/api/chat-bindings/alias-clear",
                {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID},
            )
            assert status == 200
            assert payload["result"]["removed"] is True

            _, _, listing = client.get("/api/chat-bindings")
            group = _session(listing, "group", REAL_GROUP_CHAT_ID)
            assert group["name"] == f"未命名群 · 尾号 {tail}"
            assert group["name_source"] == "fallback"
            assert group["alias"] is None

        with app.db.transaction() as tx:
            assert tx.execute("SELECT COUNT(*) AS n FROM chat_alias").fetchone()["n"] == 0
    finally:
        app.close()


def test_single_chat_alias_roundtrip(tmp_path):
    app = make_app(tmp_path)
    try:
        _ingest_without_names(
            app, msgid="alias-single", chattype="single", userid="lisi-account"
        )
        with _console(app) as client:
            status, _, _ = client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "single", "user_id": "lisi-account", "alias": "李四（财务）"},
            )
            assert status == 200
            _, _, listing = client.get("/api/chat-bindings")
            single = _session(listing, "single", "lisi-account")
            assert single["name"] == "李四（财务）"
            assert single["name_source"] == "alias"
    finally:
        app.close()


# --- 5. 改名审计 -------------------------------------------------------------


def test_rename_and_clear_are_audited_with_before_after(tmp_path):
    app = make_app(tmp_path)
    try:
        _ingest_without_names(
            app, msgid="alias-audit", chattype="group", chatid=REAL_GROUP_CHAT_ID
        )
        with _console(app) as client:
            client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID, "alias": "名字A"},
            )
            client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID, "alias": "名字B"},
            )
            client.post(
                "/api/chat-bindings/alias-clear",
                {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID},
            )

        rows = _audit_rows(app, "console.chat_alias.")
        assert [row["action"] for row in rows] == [
            "console.chat_alias.set",
            "console.chat_alias.set",
            "console.chat_alias.clear",
        ]
        assert all(row["outcome"] == "ok" for row in rows)
        assert all(row["object_type"] == "chat_alias" for row in rows)
        assert all(row["object_id"] == f"group:{REAL_GROUP_CHAT_ID}" for row in rows)

        first = json.loads(rows[0]["detail_json"])
        second = json.loads(rows[1]["detail_json"])
        cleared = json.loads(rows[2]["detail_json"])
        assert (first["alias_before"], first["alias_after"]) == (None, "名字A")
        assert (second["alias_before"], second["alias_after"]) == ("名字A", "名字B")
        assert cleared["alias_before"] == "名字B"
        assert cleared["removed"] is True
        assert cleared["session_key"] == REAL_GROUP_CHAT_ID
    finally:
        app.close()


# --- 6. 校验与登录态 ---------------------------------------------------------


def test_alias_validation_rejects_empty_too_long_and_bad_target(tmp_path):
    app = make_app(tmp_path)
    try:
        with _console(app) as client:
            cases = [
                (
                    {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID, "alias": "   "},
                    "CHAT_ALIAS_EMPTY",
                ),
                (
                    {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID, "alias": "名" * 61},
                    "CHAT_ALIAS_TOO_LONG",
                ),
                ({"chat_type": "group", "alias": "没有 chat_id"}, "CHAT_BIND_CHAT_ID_REQUIRED"),
                (
                    {"chat_type": "single", "chat_id": "x", "user_id": "y", "alias": "冲突"},
                    "CHAT_BIND_TARGET_CONFLICT",
                ),
            ]
            for body, code in cases:
                status, _, payload = client.post("/api/chat-bindings/alias", body)
                assert status == 400, (body, status, payload)
                assert payload["error"]["code"] == code
    finally:
        app.close()


def test_alias_writes_require_login(tmp_path):
    app = make_app(tmp_path)
    try:
        server = start_console(app)
        try:
            client = Client(server)
            status, _, payload = client.post(
                "/api/chat-bindings/alias",
                {"chat_type": "group", "chat_id": REAL_GROUP_CHAT_ID, "alias": "未登录"},
            )
            assert status == 401
            assert payload["error"]["code"] == "CONSOLE_UNAUTHORIZED"
            with app.db.transaction() as tx:
                assert tx.execute("SELECT COUNT(*) AS n FROM chat_alias").fetchone()["n"] == 0
        finally:
            server.stop()
    finally:
        app.close()
