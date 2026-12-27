"""会话别名（``chat_alias``）：在本机给群 / 单聊起一个可辨认的名字。

为什么需要它：企微智能机器人回调帧里**没有群名和成员名**（官方字段只有
``chatid`` / ``chattype`` / ``from.userid``，且非超管创建机器人时 ``userid`` 还是加密值），
所以 ``msg_ledger.chat_name`` / ``user_name`` 在真机上恒为空，看板只能看到一串 chat_id。
别名是纯展示层数据：不参与权限、绑定与业务判定，清除即恢复默认展示。

展示优先级（``app/console/reader.py`` 里统一实现）：

    别名 > 台账里的名称（若未来回调带上） > ``未命名群/单聊 · 尾号 XXXXXX``
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from app.errors import AppError
from app.storage.repo_binding import normalize_target

ALIAS_MAX_CHARS = 60


def normalize_alias(value: Any) -> str:
    """清理别名：去控制字符、折叠空白、去首尾空白，并校验长度。"""
    text = "" if value is None else str(value)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        raise AppError(
            "CHAT_ALIAS_EMPTY",
            "别名不能为空；要恢复默认展示请用「恢复默认」",
            doc_ref="S9",
            exit_code=2,
        )
    if len(text) > ALIAS_MAX_CHARS:
        raise AppError(
            "CHAT_ALIAS_TOO_LONG",
            f"别名最多 {ALIAS_MAX_CHARS} 个字符，收到 {len(text)} 个",
            doc_ref="S9",
            exit_code=2,
        )
    return text


class ChatAliasRepo:
    def get(
        self,
        tx: sqlite3.Connection,
        tenant_id: str,
        *,
        chat_type: str,
        chat_id: str | None = None,
        user_id: str | None = None,
    ) -> dict[str, Any] | None:
        chat, user = normalize_target(chat_type, chat_id, user_id)
        row = tx.execute(
            """
            SELECT * FROM chat_alias
             WHERE tenant_id = ? AND chat_type = ? AND chat_id = ? AND user_id = ?
            """,
            (tenant_id, chat_type, chat, user),
        ).fetchone()
        return None if row is None else dict(row)

    def all(self, tx: sqlite3.Connection, tenant_id: str) -> dict[tuple[str, str], str]:
        """会话键 ``(chat_type, chat_id 或 user_id)`` → 别名，供看板列表一次取完。"""
        rows = tx.execute(
            "SELECT chat_type, chat_id, user_id, alias FROM chat_alias WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        result: dict[tuple[str, str], str] = {}
        for row in rows:
            key = str(row["chat_id"] or row["user_id"])
            result[(str(row["chat_type"]), key)] = str(row["alias"])
        return result

    def set(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str | None = None,
        user_id: str | None = None,
        alias: str,
        actor: str,
        now: str,
    ) -> dict[str, Any]:
        """写入/覆盖别名（同一会话只保留一行）。"""
        chat, user = normalize_target(chat_type, chat_id, user_id)
        name = normalize_alias(alias)
        tx.execute(
            """
            INSERT INTO chat_alias
                (tenant_id, chat_type, chat_id, user_id, alias, created_by, created_at,
                 updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (tenant_id, chat_type, chat_id, user_id) DO UPDATE SET
                alias      = excluded.alias,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (tenant_id, chat_type, chat, user, name, actor, now, actor, now),
        )
        return (
            self.get(tx, tenant_id, chat_type=chat_type, chat_id=chat, user_id=user) or {}
        )

    def clear(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str | None = None,
        user_id: str | None = None,
    ) -> bool:
        """删除别名；返回是否真的删掉了（False 表示本来就没有）。"""
        chat, user = normalize_target(chat_type, chat_id, user_id)
        cursor = tx.execute(
            """
            DELETE FROM chat_alias
             WHERE tenant_id = ? AND chat_type = ? AND chat_id = ? AND user_id = ?
            """,
            (tenant_id, chat_type, chat, user),
        )
        return cursor.rowcount > 0
