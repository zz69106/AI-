"""会话绑定（用户新思路）：

- 新会话首次开票且无绑定时，用户只看到人话指引，错误码仍写台账；
- 看板「会话绑定」页：列出 msg_ledger 见过的群/单聊、多选保存、解绑单个、清空全部；
- scope=all 只允许群聊，且必须二次确认；所有写操作落审计。
"""

from __future__ import annotations

import json

import pytest

from app.clock import iso
from tests.console_support import Client, start_console
from tests.skeleton_support import ORDER_TEXT, frame, make_app

GROUP_TIP = (
    "这个群还没有绑定开票主体。请群管理员打开本机看板，"
    "在「会话绑定」里给这个群勾选可用的开票主体。"
)
SINGLE_TIP = (
    "你还没有绑定开票主体。请打开本机看板，"
    "在「会话绑定」里为你勾选可用的开票主体。"
)
ORG_A = "org-a"
ORG_B = "org-b"
NAME_A = "杭州甲公司"
NAME_B = "杭州乙公司"


def _add_org(app, org_id: str, name: str, tax_no: str) -> None:
    with app.db.transaction() as tx:
        app.orgs.upsert(
            tx,
            tenant_id=app.settings.tenant_id,
            org_id=org_id,
            seller_name=name,
            seller_tax_no=tax_no,
            default_invoice_type="数电普票",
            now=iso(app.clock.now()),
        )


def _prepare(tmp_path):
    """两个可选主体 + 群里/单聊各说一句话（都被 CHAT_BIND_NONE 拒绝，但会话已入台账）。"""
    app = make_app(tmp_path)
    _add_org(app, ORG_A, NAME_A, "91330100MA2ABCDE1R")
    _add_org(app, ORG_B, NAME_B, "91330100MA2ABCDE2W")
    app.gateway.ingest(frame(ORDER_TEXT, msgid="cb-group-1"))
    app.gateway.ingest(frame(ORDER_TEXT, msgid="cb-single-1", chattype="single"))
    return app


def _session(payload, chat_type: str):
    for item in payload["sessions"]:
        if item["chat_type"] == chat_type:
            return item
    raise AssertionError(f"没有 {chat_type} 会话：{payload['sessions']}")


def _audit_actions(app) -> list[str]:
    with app.db.transaction() as tx:
        return [
            str(row["action"])
            for row in tx.execute("SELECT action FROM audit_event ORDER BY id")
        ]


# --- 1. 新会话首次对话的提示文案 ---------------------------------------------


def test_group_first_message_without_binding_gets_human_guidance(tmp_path):
    app = make_app(tmp_path)
    try:
        result = app.gateway.ingest(frame(ORDER_TEXT, msgid="fresh-group"))
        assert result.accepted is False
        assert result.error_code == "CHAT_BIND_NONE"
        assert result.reply is not None and result.reply.text == GROUP_TIP
        # 用户看不到错误码，但台账里仍保留，供排查。
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "fresh-group")
        assert ledger["decision_code"] == "CHAT_BIND_NONE"
    finally:
        app.close()


def test_single_first_message_without_binding_gets_human_guidance(tmp_path):
    app = make_app(tmp_path)
    try:
        result = app.gateway.ingest(
            frame(ORDER_TEXT, msgid="fresh-single", chattype="single")
        )
        assert result.accepted is False
        assert result.error_code == "CHAT_BIND_NONE"
        assert result.reply is not None and result.reply.text == SINGLE_TIP
    finally:
        app.close()


# --- 2. 看板列出会话 ---------------------------------------------------------


def test_console_lists_sessions_from_ledger_without_tax_numbers(tmp_path):
    app = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        status, _, payload = client.get("/api/chat-bindings")
        assert status == 200

        group = _session(payload, "group")
        assert group["name"] == "测试群"
        assert group["session_key"] == "chat-1"
        assert group["scope"] == "none"
        assert group["bound_label"] == "未绑定"
        assert group["last_active_at"]

        single = _session(payload, "single")
        assert single["name"] == "张三"
        assert single["session_key"] == "zhangsan"
        assert single["bound_label"] == "未绑定"

        assert [org["seller_name"] for org in payload["orgs"]] == sorted([NAME_A, NAME_B])
        assert all("seller_tax_no" not in org for org in payload["orgs"])
        assert "91330100" not in json.dumps(payload, ensure_ascii=False)
        assert "不等于给人授权" in payload["note"]
    finally:
        server.stop()
        app.close()


# --- 3. 多选保存 / 解绑单个 / 清空全部 ---------------------------------------


def test_multi_select_save_then_remove_and_clear(tmp_path):
    app = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        status, _, payload = client.post(
            "/api/chat-bindings/save",
            {"chat_type": "group", "chat_id": "chat-1", "org_ids": [ORG_A, ORG_B]},
        )
        assert status == 200
        assert payload["result"]["scope"] == "org"
        assert {item["org_id"] for item in payload["result"]["bindings"]} == {ORG_A, ORG_B}

        _, _, listing = client.get("/api/chat-bindings")
        group = _session(listing, "group")
        assert group["scope"] == "org"
        assert {item["seller_name"] for item in group["bindings"]} == {NAME_A, NAME_B}

        # 再保存时少勾一个 → 差量解除，历史行仍保留（逻辑停用）。
        status, _, _ = client.post(
            "/api/chat-bindings/save",
            {"chat_type": "group", "chat_id": "chat-1", "org_ids": [ORG_A]},
        )
        assert status == 200
        with app.db.transaction() as tx:
            rows = [
                dict(row)
                for row in tx.execute(
                    "SELECT org_id, status FROM chat_org_binding"
                    " WHERE chat_type = 'group' AND chat_id = 'chat-1' ORDER BY org_id"
                )
            ]
        assert [(row["org_id"], row["status"]) for row in rows] == [
            (ORG_A, "active"),
            (ORG_B, "disabled"),
        ]

        # 解绑单个
        status, _, payload = client.post(
            "/api/chat-bindings/remove",
            {"chat_type": "group", "chat_id": "chat-1", "org_id": ORG_A},
        )
        assert status == 200
        assert payload["result"]["bindings"] == []

        # 单聊按 user_id 绑定
        status, _, payload = client.post(
            "/api/chat-bindings/save",
            {"chat_type": "single", "user_id": "zhangsan", "org_ids": [ORG_B]},
        )
        assert status == 200
        assert [item["org_id"] for item in payload["result"]["bindings"]] == [ORG_B]

        # 清空全部
        status, _, payload = client.post(
            "/api/chat-bindings/clear", {"chat_type": "single", "user_id": "zhangsan"}
        )
        assert status == 200
        assert payload["result"]["scope"] == "none"
        assert payload["result"]["bindings"] == []

        actions = _audit_actions(app)
        assert "console.chat_binding.save" in actions
        assert "console.chat_binding.remove" in actions
        assert "console.chat_binding.clear" in actions
    finally:
        server.stop()
        app.close()


# --- 4. scope=all 二次确认 ---------------------------------------------------


def test_scope_all_requires_group_and_explicit_confirmation(tmp_path):
    app = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        status, _, payload = client.post(
            "/api/chat-bindings/scope-all",
            {"chat_type": "group", "chat_id": "chat-1", "confirm": False},
        )
        assert status == 400
        assert payload["error"]["code"] == "CHAT_BIND_ALL_REQUIRES_ADMIN_CONFIRM"

        status, _, payload = client.post(
            "/api/chat-bindings/scope-all",
            {"chat_type": "single", "user_id": "zhangsan", "confirm": True},
        )
        assert status == 400
        assert payload["error"]["code"] == "CHAT_BIND_ALL_ONLY_GROUP"

        status, _, payload = client.post(
            "/api/chat-bindings/scope-all",
            {"chat_type": "group", "chat_id": "chat-1", "confirm": True},
        )
        assert status == 200
        assert payload["result"]["scope"] == "all"

        _, _, listing = client.get("/api/chat-bindings")
        group = _session(listing, "group")
        assert group["scope"] == "all"
        assert "全绑定" in group["bound_label"]

        # 已全绑定时再按主体保存 → 明确冲突，必须先清空。
        status, _, payload = client.post(
            "/api/chat-bindings/save",
            {"chat_type": "group", "chat_id": "chat-1", "org_ids": [ORG_A]},
        )
        assert status == 409
        assert payload["error"]["code"] == "CHAT_BIND_SCOPE_CONFLICT"

        status, _, payload = client.post(
            "/api/chat-bindings/clear", {"chat_type": "group", "chat_id": "chat-1"}
        )
        assert status == 200
        assert payload["result"]["removed_scope_all"] is True

        assert "console.chat_binding.scope_all" in _audit_actions(app)
    finally:
        server.stop()
        app.close()


# --- 5. 审计写入 -------------------------------------------------------------


def test_binding_writes_are_audited(tmp_path):
    app = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        client.post(
            "/api/chat-bindings/save",
            {"chat_type": "group", "chat_id": "chat-1", "org_ids": [ORG_A]},
        )
        client.post(
            "/api/chat-bindings/remove",
            {"chat_type": "group", "chat_id": "chat-1", "org_id": ORG_A},
        )
        client.post("/api/chat-bindings/clear", {"chat_type": "group", "chat_id": "chat-1"})
        client.post(
            "/api/chat-bindings/scope-all",
            {"chat_type": "group", "chat_id": "chat-1", "confirm": True},
        )

        with app.db.transaction() as tx:
            rows = [
                dict(row)
                for row in tx.execute(
                    "SELECT action, outcome, actor, object_type, detail_json FROM audit_event"
                    " WHERE action LIKE 'console.chat_binding.%' ORDER BY id"
                )
            ]
        actions = [row["action"] for row in rows]
        assert actions == [
            "console.chat_binding.save",
            "console.chat_binding.remove",
            "console.chat_binding.clear",
            "console.chat_binding.scope_all",
        ]
        assert all(row["outcome"] == "ok" for row in rows)
        assert all(row["object_type"] == "chat_org_binding" for row in rows)
        scope_detail = json.loads(rows[-1]["detail_json"])
        assert scope_detail["confirmed_internal_admin_group"] is True
    finally:
        server.stop()
        app.close()


# --- 6. 写接口同样要求登录态 -------------------------------------------------


def test_binding_writes_require_login(tmp_path):
    app = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        status, _, payload = client.post(
            "/api/chat-bindings/save",
            {"chat_type": "group", "chat_id": "chat-1", "org_ids": [ORG_A]},
        )
        assert status == 401
        assert payload["error"]["code"] == "CONSOLE_UNAUTHORIZED"
        with app.db.transaction() as tx:
            assert tx.execute("SELECT COUNT(*) AS n FROM chat_org_binding").fetchone()["n"] == 0
    finally:
        server.stop()
        app.close()
