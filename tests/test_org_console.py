"""单位库 + 会话库双向管理。

覆盖四类硬约束：

1. 迁移 0005 给 ``org_catalog`` 补登录手机号 / 密码密文 / 启用状态（生成列）；
2. 密码只存密文：DPAPI（Windows）或本机密钥文件（非 Windows 降级），
   解密失败必须报错而不是返回空串；审计里绝不出现明文；
3. 单位页与会话页写同一张 ``chat_org_binding``，两侧互相可见；
4. 删除仍有绑定的单位时先提示「该单位绑定了 N 个会话，确定删除？」。
"""

from __future__ import annotations

import json

import pytest

from app.clock import iso
from app.errors import AppError
from app.security.local_secret import MASK, SecretCipher, mask_password
from app.storage.db import Database
from app.storage.migrate import apply_migrations
from tests.console_support import Client, start_console
from tests.skeleton_support import ORDER_TEXT, clock, frame, make_app

TAX_A = "91330100MA2ABCDE1R"
TAX_B = "91330100MA2ABCDE2W"
NAME_A = "杭州甲单位"
NAME_B = "杭州乙单位"
PHONE_A = "13800000001"
PASSWORD_A = "Synthetic#Pass1"
PASSWORD_A2 = "Synthetic#Pass2"


# --- 1. 迁移 -----------------------------------------------------------------


def test_migration_0005_adds_credentials_and_enabled_generated_column(tmp_path):
    db = Database(tmp_path / "migrate.db")
    try:
        applied = apply_migrations(db, clock=clock())
        assert "0005" in applied

        columns = {
            str(row["name"])
            for row in db.conn.execute("PRAGMA table_xinfo(org_catalog)")
        }
        assert {"login_phone", "password_cipher", "enabled"} <= columns

        now = iso(clock().now())
        with db.transaction() as tx:
            tx.execute(
                "INSERT INTO org_catalog (tenant_id, org_id, seller_name, seller_tax_no,"
                " status, updated_at) VALUES ('t', 'org-1', '甲', ?, 'active', ?)",
                (TAX_A, now),
            )
            tx.execute(
                "INSERT INTO org_catalog (tenant_id, org_id, seller_name, seller_tax_no,"
                " status, updated_at) VALUES ('t', 'org-2', '乙', ?, 'inactive', ?)",
                (TAX_B, now),
            )
        rows = {
            str(row["org_id"]): dict(row)
            for row in db.conn.execute(
                "SELECT org_id, status, enabled, login_phone, password_cipher"
                " FROM org_catalog ORDER BY org_id"
            )
        }
        # enabled 是 status 的只读派生列：启用=1，停用=0。
        assert rows["org-1"]["enabled"] == 1
        assert rows["org-2"]["enabled"] == 0
        assert rows["org-1"]["login_phone"] == ""
        assert rows["org-1"]["password_cipher"] is None
    finally:
        db.close()


# --- 2. 密码加密 / 打码 / 解密失败 -------------------------------------------


def test_secret_cipher_roundtrip_mask_and_local_key_permissions(tmp_path):
    key_path = tmp_path / "console-secret.key"
    cipher = SecretCipher(key_path=key_path, backend="localkey")
    token = cipher.encrypt(PASSWORD_A)

    assert token.startswith("localkey:v1:")
    assert PASSWORD_A not in token
    assert cipher.decrypt(token) == PASSWORD_A
    assert key_path.is_file()
    assert (key_path.stat().st_mode & 0o777) == 0o600

    assert mask_password(PASSWORD_A) == MASK
    assert mask_password("") == ""

    info = cipher.describe()
    assert info["backend"] == "localkey"
    assert info["dpapi"] is False
    assert "DPAPI 不可用" in str(info["note"])


def test_secret_cipher_decrypt_failures_are_explicit(tmp_path):
    cipher = SecretCipher(key_path=tmp_path / "k.key", backend="localkey")
    token = cipher.encrypt(PASSWORD_A)
    tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")

    with pytest.raises(AppError) as broken:
        cipher.decrypt(tampered)
    assert broken.value.code == "ORG_PASSWORD_DECRYPT_FAILED"
    assert "解密失败" in broken.value.message

    with pytest.raises(AppError) as unknown:
        cipher.decrypt("plain-or-unknown:v9:whatever")
    assert unknown.value.code == "ORG_PASSWORD_FORMAT_UNKNOWN"

    # 本机密钥文件被删：明确说密钥文件不见了，而不是静默返回空串。
    cipher.key_path.unlink()
    with pytest.raises(AppError) as missing:
        cipher.decrypt(token)
    assert missing.value.code == "ORG_PASSWORD_DECRYPT_FAILED"
    assert "密钥文件" in missing.value.message

    # DPAPI 密文在非 Windows 上也是明确报错（不是崩溃）。
    dpapi_cipher = SecretCipher(key_path=tmp_path / "k2.key", backend="localkey")
    with pytest.raises(AppError) as dpapi:
        dpapi_cipher.decrypt("dpapi:v1:AAAA")
    assert dpapi.value.code == "ORG_PASSWORD_DECRYPT_FAILED"
    assert "Windows" in dpapi.value.message


# --- 3. 单位增删改 + 列表回显 + 密码显示 ---------------------------------------


def _prepare_app(tmp_path):
    app = make_app(tmp_path)
    app.gateway.ingest(frame(ORDER_TEXT, msgid="org-group-1"))
    app.gateway.ingest(frame(ORDER_TEXT, msgid="org-single-1", chattype="single"))
    return app


def _audit_rows(app, action: str) -> list[dict]:
    with app.db.transaction() as tx:
        return [
            dict(row)
            for row in tx.execute(
                "SELECT action, outcome, object_type, object_id, detail_json"
                " FROM audit_event WHERE action = ? ORDER BY id",
                (action,),
            )
        ]


def _add_org(client, *, name=NAME_A, tax=TAX_A, phone=PHONE_A, password=PASSWORD_A):
    status, _, payload = client.post(
        "/api/orgs/save",
        {
            "seller_name": name,
            "seller_tax_no": tax,
            "login_phone": phone,
            "password": password,
            "default_invoice_type": "数电普票",
        },
    )
    assert status == 200, payload
    return payload["result"]


def test_org_crud_list_shows_full_fields_and_password_reveal(tmp_path):
    app = _prepare_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        org = _add_org(client)
        assert org["seller_name"] == NAME_A
        assert org["seller_tax_no"] == TAX_A
        assert org["login_phone"] == PHONE_A
        assert org["has_password"] is True
        assert org["enabled"] is True
        assert "password" not in org

        status, _, listing = client.get("/api/orgs")
        assert status == 200
        assert listing["crypto"]["backend"] in ("localkey", "dpapi")
        assert listing["orgs"][0]["seller_tax_no"] == TAX_A
        assert listing["orgs"][0]["login_phone"] == PHONE_A
        dumped = json.dumps(listing, ensure_ascii=False)
        assert PASSWORD_A not in dumped
        assert "localkey:v1:" not in dumped and "dpapi:v1:" not in dumped

        status, _, revealed = client.post(
            "/api/orgs/reveal-password", {"org_id": org["org_id"]}
        )
        assert status == 200
        assert revealed["result"]["password"] == PASSWORD_A

        # 编辑：密码留空不改；改名与手机号生效。
        status, _, updated = client.post(
            "/api/orgs/save",
            {
                "org_id": org["org_id"],
                "seller_name": NAME_A + "（改名）",
                "seller_tax_no": TAX_A,
                "login_phone": "13800000009",
                "password": "",
                "default_invoice_type": "数电专票",
            },
        )
        assert status == 200
        assert updated["result"]["seller_name"] == NAME_A + "（改名）"
        assert updated["result"]["login_phone"] == "13800000009"
        assert updated["result"]["has_password"] is True
        assert client.post("/api/orgs/reveal-password", {"org_id": org["org_id"]})[2]["result"][
            "password"
        ] == PASSWORD_A

        # 改密码：只写密文，明文只出现在本次响应里。
        status, _, _ = client.post(
            "/api/orgs/save",
            {
                "org_id": org["org_id"],
                "seller_name": NAME_A + "（改名）",
                "seller_tax_no": TAX_A,
                "login_phone": "13800000009",
                "password": PASSWORD_A2,
                "default_invoice_type": "数电专票",
            },
        )
        assert status == 200
        assert client.post("/api/orgs/reveal-password", {"org_id": org["org_id"]})[2]["result"][
            "password"
        ] == PASSWORD_A2

        # 停用 / 启用。
        status, _, disabled = client.post(
            "/api/orgs/status", {"org_id": org["org_id"], "status": "inactive"}
        )
        assert status == 200
        assert disabled["result"]["enabled"] is False
        status, _, enabled = client.post(
            "/api/orgs/status", {"org_id": org["org_id"], "status": "active"}
        )
        assert status == 200
        assert enabled["result"]["enabled"] is True

        with app.db.transaction() as tx:
            stored = tx.execute(
                "SELECT login_phone, password_cipher FROM org_catalog WHERE org_id = ?",
                (org["org_id"],),
            ).fetchone()
        assert stored["login_phone"] == "13800000009"
        assert stored["password_cipher"] != PASSWORD_A2
        assert stored["password_cipher"].startswith(("localkey:v1:", "dpapi:v1:"))

        # 审计：只记"改过密码"，任何 detail 里都没有明文。
        rows = _audit_rows(app, "console.org.update") + _audit_rows(app, "console.org.add")
        assert rows
        details = [row["detail_json"] or "" for row in rows]
        assert all(PASSWORD_A not in text and PASSWORD_A2 not in text for text in details)
        assert any(json.loads(text).get("password_changed") is True for text in details)
    finally:
        server.stop()
        app.close()


def test_org_edit_rejects_tax_no_change_and_password_failure_is_error(tmp_path):
    app = _prepare_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        org = _add_org(client)

        status, _, payload = client.post(
            "/api/orgs/save",
            {
                "org_id": org["org_id"],
                "seller_name": NAME_A,
                "seller_tax_no": TAX_B,
                "login_phone": PHONE_A,
                "password": "",
            },
        )
        assert status == 400
        assert payload["error"]["code"] == "ORG_TAX_NO_IMMUTABLE"

        # 没有密码的单位：显示密码返回明确错误，不是空串。
        status, _, no_pwd = client.post(
            "/api/orgs/save",
            {
                "seller_name": NAME_B,
                "seller_tax_no": TAX_B,
                "login_phone": "",
                "password": "",
            },
        )
        assert status == 200
        status, _, payload = client.post(
            "/api/orgs/reveal-password", {"org_id": no_pwd["result"]["org_id"]}
        )
        assert status == 409
        assert payload["error"]["code"] == "ORG_PASSWORD_EMPTY"

        # 密文损坏：页面拿到的是 409 + 原因，不是静默的空。
        with app.db.transaction() as tx:
            tx.execute(
                "UPDATE org_catalog SET password_cipher = ? WHERE org_id = ?",
                ("localkey:v1:AAAA", org["org_id"]),
            )
        status, _, payload = client.post(
            "/api/orgs/reveal-password", {"org_id": org["org_id"]}
        )
        assert status == 409
        assert payload["error"]["code"] == "ORG_PASSWORD_DECRYPT_FAILED"
        assert "解密失败" in payload["error"]["message"]
    finally:
        server.stop()
        app.close()


# --- 4. 双向绑定一致 ---------------------------------------------------------


def _session(payload, chat_type: str):
    for item in payload["sessions"]:
        if item["chat_type"] == chat_type:
            return item
    raise AssertionError(f"没有 {chat_type} 会话：{payload['sessions']}")


def _org_by_id(payload, org_id: str):
    for item in payload["orgs"]:
        if item["org_id"] == org_id:
            return item
    raise AssertionError(f"没有单位 {org_id}：{payload['orgs']}")


def test_binding_is_visible_from_both_org_and_chat_pages(tmp_path):
    app = _prepare_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        org_a = _add_org(client, name=NAME_A, tax=TAX_A)
        org_b = _add_org(client, name=NAME_B, tax=TAX_B, phone="13800000002", password="")

        # 单位页 → 绑定会话（一次绑群 + 单聊）
        status, _, result = client.post(
            "/api/orgs/bind-sessions",
            {
                "org_id": org_a["org_id"],
                "sessions": [
                    {"chat_type": "group", "chat_id": "chat-1"},
                    {"chat_type": "single", "user_id": "zhangsan"},
                ],
            },
        )
        assert status == 200, result
        assert result["result"]["bound_count"] == 2

        _, _, chat_view = client.get("/api/chat-bindings")
        assert NAME_A in _session(chat_view, "group")["bound_label"]
        assert NAME_A in _session(chat_view, "single")["bound_label"]

        # 会话页 → 改成绑乙单位；单位页刷新后甲应为 0、乙为 1，且名字带顿号规则。
        status, _, _ = client.post(
            "/api/chat-bindings/save",
            {"chat_type": "group", "chat_id": "chat-1", "org_ids": [org_b["org_id"]]},
        )
        assert status == 200

        _, _, org_view = client.get("/api/orgs")
        assert _org_by_id(org_view, org_a["org_id"])["bound_count"] == 1
        assert _org_by_id(org_view, org_a["org_id"])["bound_label"] == "张三（单聊）"
        b = _org_by_id(org_view, org_b["org_id"])
        assert b["bound_count"] == 1
        assert b["bound_label"] == "测试群（群）"
        _, _, chat_view = client.get("/api/chat-bindings")
        assert _session(chat_view, "group")["bound_label"] == NAME_B

        # 两边的写操作都进审计，且审计里没有密码。
        actions = {row["action"] for row in _all_audits(app)}
        assert "console.org.bind_sessions" in actions
        assert "console.chat_binding.save" in actions
        assert all(PASSWORD_A not in (row["detail_json"] or "") for row in _all_audits(app))
    finally:
        server.stop()
        app.close()


def _all_audits(app) -> list[dict]:
    with app.db.transaction() as tx:
        return [
            dict(row)
            for row in tx.execute(
                "SELECT action, detail_json FROM audit_event ORDER BY id"
            )
        ]


def test_org_bind_sessions_skips_or_rejects_all_scope_group(tmp_path):
    app = _prepare_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        org = _add_org(client)
        status, _, _ = client.post(
            "/api/chat-bindings/scope-all",
            {"chat_type": "group", "chat_id": "chat-1", "confirm": True},
        )
        assert status == 200

        status, _, payload = client.post(
            "/api/orgs/bind-sessions",
            {
                "org_id": org["org_id"],
                "sessions": [{"chat_type": "group", "chat_id": "chat-1"}],
            },
        )
        assert status == 409
        assert payload["error"]["code"] == "CHAT_BIND_SCOPE_CONFLICT"
    finally:
        server.stop()
        app.close()


# --- 5. 删除有关联时的提示 ---------------------------------------------------


def test_delete_org_with_bindings_prompts_then_unbinds_everywhere(tmp_path):
    app = _prepare_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        org = _add_org(client)
        client.post(
            "/api/orgs/bind-sessions",
            {
                "org_id": org["org_id"],
                "sessions": [
                    {"chat_type": "group", "chat_id": "chat-1"},
                    {"chat_type": "single", "user_id": "zhangsan"},
                ],
            },
        )

        status, _, payload = client.post(
            "/api/orgs/delete", {"org_id": org["org_id"], "confirm": False}
        )
        assert status == 409
        assert payload["error"]["code"] == "ORG_HAS_BINDINGS"
        assert payload["error"]["message"] == "该单位绑定了 2 个会话，确定删除？"
        assert payload["error"]["detail"]["binding_count"] == 2

        # 未确认时什么都没动。
        _, _, org_view = client.get("/api/orgs")
        assert _org_by_id(org_view, org["org_id"])["bound_count"] == 2

        status, _, result = client.post(
            "/api/orgs/delete", {"org_id": org["org_id"], "confirm": True}
        )
        assert status == 200
        assert result["result"]["deleted"] is True
        assert result["result"]["disabled_bindings"] == 2

        _, _, org_view = client.get("/api/orgs")
        assert org_view["orgs"] == []
        _, _, chat_view = client.get("/api/chat-bindings")
        assert _session(chat_view, "group")["bound_label"] == "未绑定"
        assert _session(chat_view, "single")["bound_label"] == "未绑定"

        assert _audit_rows(app, "console.org.delete")[0]["outcome"] == "ok"
    finally:
        server.stop()
        app.close()


# --- 6. 未命名会话显示尾号 ---------------------------------------------------


def test_unnamed_sessions_fall_back_to_tail_six(tmp_path):
    app = make_app(tmp_path)
    group = frame(ORDER_TEXT, msgid="unnamed-group")
    group["chatname"] = ""
    group["chatid"] = "chat-abcdef123456"
    app.gateway.ingest(group)
    single = frame(ORDER_TEXT, msgid="unnamed-single", chattype="single")
    single["username"] = ""
    app.gateway.ingest(single)

    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        _, _, chat_view = client.get("/api/chat-bindings")
        assert _session(chat_view, "group")["name"] == "未命名群 · 尾号 123456"
        assert _session(chat_view, "single")["name"].startswith("未命名单聊 · 尾号 ")

        _, _, org_view = client.get("/api/orgs")
        assert _session(org_view, "group")["name"] == "未命名群 · 尾号 123456"
    finally:
        server.stop()
        app.close()


# --- 7. 写接口要求登录态 -----------------------------------------------------


def test_org_writes_require_login(tmp_path):
    app = _prepare_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        for path, body in (
            ("/api/orgs/save", {"seller_name": NAME_A, "seller_tax_no": TAX_A}),
            ("/api/orgs/status", {"org_id": "x", "status": "inactive"}),
            ("/api/orgs/delete", {"org_id": "x", "confirm": True}),
            ("/api/orgs/bind-sessions", {"org_id": "x", "sessions": []}),
            ("/api/orgs/reveal-password", {"org_id": "x"}),
        ):
            status, _, payload = client.post(path, body)
            assert status == 401, (path, payload)
            assert payload["error"]["code"] == "CONSOLE_UNAUTHORIZED"
        with app.db.transaction() as tx:
            assert tx.execute("SELECT COUNT(*) AS n FROM org_catalog").fetchone()["n"] == 0
    finally:
        server.stop()
        app.close()


# --- 8. 单测直接读审计：密码永远不会落进 detail -------------------------------


def test_password_never_appears_in_audit_or_database_plaintext(tmp_path):
    app = _prepare_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        _add_org(client)
        with app.db.transaction() as tx:
            row = tx.execute(
                "SELECT password_cipher FROM org_catalog"
            ).fetchone()
            audits = " ".join(
                str(item["detail_json"] or "")
                for item in tx.execute("SELECT detail_json FROM audit_event")
            )
        assert PASSWORD_A not in str(row["password_cipher"])
        assert PASSWORD_A not in audits
    finally:
        server.stop()
        app.close()
