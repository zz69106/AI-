"""会话级开票主体范围（``chat_org_binding``）。

本表回答的是「这个群 / 这个人**可以**选哪些主体」，不是「这个人**被授权**开哪些主体」：

* 会话范围 ``C``：群按 ``(tenant_id, chat_id)``，单聊按 ``(tenant_id, user_id)``；
* 用户可开集合 ``U``：仍由 ``org_catalog`` + ``staff_org_grant`` 决定（``OrgRepo.may_select``）；
* 真正可选 = ``C ∩ U``，由 ``app/orchestrator/org_binding.py`` 计算，本模块只做读写原语。

两个刻意设计：

1. **删除是逻辑停用**（``status='disabled'``），不物理删行；重新 ``bind-add`` 会复用原行并
   把状态改回 ``active``，这样同一会话 × 主体的历史不会断；
2. ``scope='all'`` 是显式全绑定，只允许群聊；它**不绕过授权**——解析时仍要与 ``U`` 求交集。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.errors import AppError

CHAT_TYPES = ("group", "single")
SCOPES = ("org", "all")
STATUSES = ("active", "disabled")


def _target(chat_type: str, chat_id: str | None, user_id: str | None) -> tuple[str, str]:
    """把两种形态归一成 ``(chat_id, user_id)``，非法组合直接拒绝。"""
    if chat_type not in CHAT_TYPES:
        raise AppError(
            "CHAT_BIND_CHAT_TYPE_INVALID",
            f"chat_type 只支持 {'/'.join(CHAT_TYPES)}，收到 {chat_type!r}",
            exit_code=2,
        )
    chat = str(chat_id or "").strip()
    user = str(user_id or "").strip()
    if chat_type == "group":
        if not chat:
            raise AppError("CHAT_BIND_CHAT_ID_REQUIRED", "群聊绑定必须给 --chat-id", exit_code=2)
        if user:
            raise AppError(
                "CHAT_BIND_TARGET_CONFLICT", "群聊绑定按 chat_id，不能同时给 --user-id", exit_code=2
            )
        return chat, ""
    if not user:
        raise AppError("CHAT_BIND_USER_REQUIRED", "单聊绑定必须给 --user-id", exit_code=2)
    if chat:
        raise AppError(
            "CHAT_BIND_TARGET_CONFLICT", "单聊绑定按 user_id，不能同时给 --chat-id", exit_code=2
        )
    return "", user


def normalize_target(
    chat_type: str, chat_id: str | None = None, user_id: str | None = None
) -> tuple[str, str]:
    """把两种形态归一成 ``(chat_id, user_id)``，非法组合直接拒绝。

    看板写操作与 CLI 共用这一口径，避免"界面能存进去、解析读不出来"的漂移。
    """
    return _target(chat_type, chat_id, user_id)


class ChatBindingRepo:
    # --- 读 -----------------------------------------------------------------

    def active(
        self,
        tx: sqlite3.Connection,
        tenant_id: str,
        *,
        chat_type: str,
        chat_id: str | None = None,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """取生效中的绑定行（解析只用这个，不看已停用行）。"""
        if chat_type not in CHAT_TYPES:
            raise AppError(
                "CHAT_BIND_CHAT_TYPE_INVALID",
                f"chat_type 只支持 {'/'.join(CHAT_TYPES)}，收到 {chat_type!r}",
                exit_code=2,
            )
        sql = (
            "SELECT * FROM chat_org_binding "
            "WHERE tenant_id = ? AND chat_type = ? AND status = 'active'"
        )
        params: list[Any] = [tenant_id, chat_type]
        if chat_type == "group":
            chat = str(chat_id or "").strip()
            if not chat:
                raise AppError("CHAT_BIND_CHAT_ID_REQUIRED", "群聊绑定缺少 chat_id", exit_code=2)
            sql += " AND chat_id = ?"
            params.append(chat)
        else:
            user = str(user_id or "").strip()
            if not user:
                raise AppError("CHAT_BIND_USER_REQUIRED", "单聊绑定缺少 user_id", exit_code=2)
            sql += " AND user_id = ?"
            params.append(user)
        rows = tx.execute(sql + " ORDER BY scope, org_id, id", params).fetchall()
        return [dict(row) for row in rows]

    def list(
        self,
        tx: sqlite3.Connection,
        tenant_id: str,
        *,
        chat_type: str | None = None,
        chat_id: str | None = None,
        user_id: str | None = None,
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        """列出绑定（带主体名称），供 CLI / 排障使用。"""
        sql = """
            SELECT b.*, o.seller_name, o.status AS org_status
              FROM chat_org_binding b
              LEFT JOIN org_catalog o
                     ON o.tenant_id = b.tenant_id AND o.org_id = b.org_id
             WHERE b.tenant_id = ?
        """
        params: list[Any] = [tenant_id]
        if chat_type is not None:
            if chat_type not in CHAT_TYPES:
                raise AppError(
                    "CHAT_BIND_CHAT_TYPE_INVALID",
                    f"chat_type 只支持 {'/'.join(CHAT_TYPES)}，收到 {chat_type!r}",
                    exit_code=2,
                )
            sql += " AND b.chat_type = ?"
            params.append(chat_type)
        if chat_id:
            sql += " AND b.chat_id = ?"
            params.append(str(chat_id).strip())
        if user_id:
            sql += " AND b.user_id = ?"
            params.append(str(user_id).strip())
        if not include_disabled:
            sql += " AND b.status = 'active'"
        sql += " ORDER BY b.chat_type, b.chat_id, b.user_id, b.scope, b.org_id, b.id"
        rows = tx.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def find_org(
        self,
        tx: sqlite3.Connection,
        tenant_id: str,
        *,
        chat_type: str,
        chat_id: str | None,
        user_id: str | None,
        org_id: str,
    ) -> dict[str, Any] | None:
        chat, user = _target(chat_type, chat_id, user_id)
        row = tx.execute(
            """
            SELECT * FROM chat_org_binding
             WHERE tenant_id = ? AND chat_type = ? AND chat_id = ? AND user_id = ? AND org_id = ?
            """,
            (tenant_id, chat_type, chat, user, str(org_id or "").strip()),
        ).fetchone()
        return None if row is None else dict(row)

    def find_all(
        self,
        tx: sqlite3.Connection,
        tenant_id: str,
        *,
        chat_type: str,
        chat_id: str | None,
        user_id: str | None,
    ) -> dict[str, Any] | None:
        chat, _ = _target(chat_type, chat_id, user_id)
        if chat_type != "group":
            raise AppError("CHAT_BIND_ALL_ONLY_GROUP", "scope=all 只允许群聊绑定", exit_code=2)
        row = tx.execute(
            """
            SELECT * FROM chat_org_binding
             WHERE tenant_id = ? AND chat_type = 'group' AND chat_id = ? AND org_id IS NULL
            """,
            (tenant_id, chat),
        ).fetchone()
        return None if row is None else dict(row)

    def for_org(
        self,
        tx: sqlite3.Connection,
        tenant_id: str,
        org_id: str,
        *,
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        """某主体当前绑定的会话（单位库反向管理用，与 ``list`` 是同一张表）。"""
        sql = (
            "SELECT b.*, o.seller_name, o.status AS org_status"
            " FROM chat_org_binding b"
            " LEFT JOIN org_catalog o"
            "        ON o.tenant_id = b.tenant_id AND o.org_id = b.org_id"
            " WHERE b.tenant_id = ? AND b.org_id = ?"
        )
        params: list[Any] = [tenant_id, str(org_id or "").strip()]
        if not include_disabled:
            sql += " AND b.status = 'active'"
        rows = tx.execute(sql + " ORDER BY b.chat_type, b.chat_id, b.user_id, b.id", params).fetchall()
        return [dict(row) for row in rows]

    def count_active_for_org(self, tx: sqlite3.Connection, tenant_id: str, org_id: str) -> int:
        """生效中的会话数（删除主体前的提示与二次确认都靠它）。"""
        row = tx.execute(
            """
            SELECT COUNT(*) AS n FROM chat_org_binding
             WHERE tenant_id = ? AND org_id = ? AND status = 'active'
            """,
            (tenant_id, str(org_id or "").strip()),
        ).fetchone()
        return int(row["n"] if row is not None else 0)

    # --- 写 -----------------------------------------------------------------

    def add_org(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str | None = None,
        user_id: str | None = None,
        org_id: str,
        is_default: bool = False,
        created_by: str,
        now: str,
    ) -> dict[str, Any]:
        """绑定一个具体主体；重复绑定幂等，停用行会被重新激活。"""
        chat, user = _target(chat_type, chat_id, user_id)
        org = str(org_id or "").strip()
        if not org:
            raise AppError("CHAT_BIND_ORG_REQUIRED", "绑定具体主体必须给 --org-id", exit_code=2)
        if is_default and chat_type != "single":
            raise AppError(
                "CHAT_BIND_DEFAULT_ONLY_SINGLE", "--default 只对单聊绑定有意义", exit_code=2
            )

        if chat_type == "group":
            all_row = self.find_all(
                tx, tenant_id, chat_type="group", chat_id=chat, user_id=None
            )
            if all_row is not None and all_row["status"] == "active":
                raise AppError(
                    "CHAT_BIND_SCOPE_CONFLICT",
                    "该群已是 scope=all 全绑定；要改为按主体绑定，请先 bind-remove --all",
                )

        existing = self.find_org(
            tx,
            tenant_id,
            chat_type=chat_type,
            chat_id=chat,
            user_id=user,
            org_id=org,
        )
        if existing is not None and existing["status"] == "active":
            if is_default and existing["is_default"] != 1:
                self._set_default(
                    tx, tenant_id=tenant_id, chat_type=chat_type, chat_id=chat, user_id=user,
                    org_id=org, now=now,
                )
                return {
                    **existing,
                    "is_default": 1,
                    "created": False,
                    "reactivated": False,
                    "changed": True,
                }
            return {
                **existing,
                "created": False,
                "reactivated": False,
                "changed": False,
            }

        if is_default:
            self._clear_default(
                tx, tenant_id=tenant_id, chat_type=chat_type, chat_id=chat, user_id=user, now=now
            )
        if existing is not None:
            tx.execute(
                """
                UPDATE chat_org_binding
                   SET scope = 'org', is_default = ?, status = 'active',
                       created_by = ?, updated_at = ?,
                       disabled_by = NULL, disabled_at = NULL
                 WHERE id = ?
                """,
                (1 if is_default else 0, created_by, now, existing["id"]),
            )
        else:
            tx.execute(
                """
                INSERT INTO chat_org_binding
                    (tenant_id, chat_type, chat_id, user_id, scope, org_id, is_default,
                     status, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'org', ?, ?, 'active', ?, ?, ?)
                """,
                (tenant_id, chat_type, chat, user, org, 1 if is_default else 0, created_by, now, now),
            )
        row = self.find_org(
            tx, tenant_id, chat_type=chat_type, chat_id=chat, user_id=user, org_id=org
        ) or {}
        return {**row, "created": existing is None, "reactivated": existing is not None, "changed": True}

    def add_all(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_id: str,
        created_by: str,
        now: str,
    ) -> dict[str, Any]:
        """群聊显式全绑定（scope=all）；与按主体绑定互斥。"""
        chat, _ = _target("group", chat_id, None)
        active_orgs = tx.execute(
            """
            SELECT COUNT(*) AS c FROM chat_org_binding
             WHERE tenant_id = ? AND chat_type = 'group' AND chat_id = ?
               AND org_id IS NOT NULL AND status = 'active'
            """,
            (tenant_id, chat),
        ).fetchone()["c"]
        if active_orgs:
            raise AppError(
                "CHAT_BIND_SCOPE_CONFLICT",
                "该群已有按主体绑定；要改为 scope=all，请先 bind-remove 掉这些主体",
            )

        existing = self.find_all(
            tx, tenant_id, chat_type="group", chat_id=chat, user_id=None
        )
        if existing is not None and existing["status"] == "active":
            return {**existing, "created": False, "reactivated": False, "changed": False}
        if existing is not None:
            tx.execute(
                """
                UPDATE chat_org_binding
                   SET status = 'active', created_by = ?, updated_at = ?,
                       disabled_by = NULL, disabled_at = NULL
                 WHERE id = ?
                """,
                (created_by, now, existing["id"]),
            )
        else:
            tx.execute(
                """
                INSERT INTO chat_org_binding
                    (tenant_id, chat_type, chat_id, user_id, scope, org_id, is_default,
                     status, created_by, created_at, updated_at)
                VALUES (?, 'group', ?, '', 'all', NULL, 0, 'active', ?, ?, ?)
                """,
                (tenant_id, chat, created_by, now, now),
            )
        row = self.find_all(
            tx, tenant_id, chat_type="group", chat_id=chat, user_id=None
        ) or {}
        return {**row, "created": existing is None, "reactivated": existing is not None, "changed": True}

    def remove_org(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str | None = None,
        user_id: str | None = None,
        org_id: str,
        removed_by: str,
        now: str,
    ) -> dict[str, Any]:
        """停用一条具体主体绑定（不物理删除）。"""
        existing = self.find_org(
            tx,
            tenant_id,
            chat_type=chat_type,
            chat_id=chat_id,
            user_id=user_id,
            org_id=org_id,
        )
        if existing is None or existing["status"] != "active":
            raise AppError("CHAT_BIND_NOT_FOUND", f"没有生效中的绑定：{org_id}")
        tx.execute(
            """
            UPDATE chat_org_binding
               SET status = 'disabled', is_default = 0, disabled_by = ?, disabled_at = ?, updated_at = ?
             WHERE id = ?
            """,
            (removed_by, now, now, existing["id"]),
        )
        row = self.find_org(
            tx, tenant_id, chat_type=chat_type, chat_id=chat_id, user_id=user_id, org_id=org_id
        ) or {}
        return {**row, "changed": True}

    def remove_all(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_id: str,
        removed_by: str,
        now: str,
    ) -> dict[str, Any]:
        """停用群聊的 scope=all 全绑定。"""
        existing = self.find_all(
            tx, tenant_id, chat_type="group", chat_id=chat_id, user_id=None
        )
        if existing is None or existing["status"] != "active":
            raise AppError("CHAT_BIND_NOT_FOUND", "没有生效中的 scope=all 全绑定")
        tx.execute(
            """
            UPDATE chat_org_binding
               SET status = 'disabled', disabled_by = ?, disabled_at = ?, updated_at = ?
             WHERE id = ?
            """,
            (removed_by, now, now, existing["id"]),
        )
        row = self.find_all(
            tx, tenant_id, chat_type="group", chat_id=chat_id, user_id=None
        ) or {}
        return {**row, "changed": True}

    # --- 内部 ---------------------------------------------------------------

    def _clear_default(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str,
        user_id: str,
        now: str,
    ) -> None:
        if chat_type != "single":
            return
        tx.execute(
            """
            UPDATE chat_org_binding
               SET is_default = 0, updated_at = ?
             WHERE tenant_id = ? AND chat_type = 'single' AND user_id = ?
               AND is_default = 1 AND status = 'active'
            """,
            (now, tenant_id, user_id),
        )

    def _set_default(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str,
        user_id: str,
        org_id: str,
        now: str,
    ) -> None:
        self._clear_default(
            tx,
            tenant_id=tenant_id,
            chat_type=chat_type,
            chat_id=chat_id,
            user_id=user_id,
            now=now,
        )
        tx.execute(
            """
            UPDATE chat_org_binding
               SET is_default = 1, updated_at = ?
             WHERE tenant_id = ? AND chat_type = 'single' AND user_id = ?
               AND org_id = ? AND status = 'active'
            """,
            (now, tenant_id, user_id, org_id),
        )
