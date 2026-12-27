"""会话最近消息（``chat_last_message``）：看板「这个群最后说了句什么」。

明确边界（实现时不要越界）：

* **不是审计**：不写 ``audit_event``，不承担追溯职责；
* **不进模型上下文**：不参与意图解析、主体选择、开票判定；
* **只用于看板展示**：会话绑定页的「最近消息」列与「可能的名字」提示；
* **每会话只留最新一条**：靠唯一索引 + ``received_at`` 条件 upsert，历史不保留；
* **敏感内容先打码再截断**：疑似税号 / 手机号 / 身份证复用 ``app.security.redact``
  的打码能力，库里不沉淀明文隐私；正文最多保存前 40 个字。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.security.redact import mask_sensitive
from app.storage.repo_binding import normalize_target

#: 正文入库上限：按字符数截断（不是字节），与看板展示口径一致。
LAST_MESSAGE_STORE_MAX_CHARS = 40


class ChatLastMessageRepo:
    def upsert(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str | None = None,
        user_id: str | None = None,
        msg_type: str,
        text: str | None,
        received_at: str,
        now: str,
    ) -> dict[str, Any] | None:
        """写入/覆盖会话最近一条消息（调用方保证会话键非空）。

        只有 ``received_at`` 不早于库里现有时间才覆盖：重投的旧消息不会把
        新消息顶掉（同一时间戳的重投内容相同，覆盖无副作用）。
        """
        chat, user = normalize_target(chat_type, chat_id, user_id)
        masked = mask_sensitive(str(text or ""))
        truncated = len(masked) > LAST_MESSAGE_STORE_MAX_CHARS
        stored = masked[:LAST_MESSAGE_STORE_MAX_CHARS]
        cursor = tx.execute(
            """
            INSERT INTO chat_last_message (
                tenant_id, chat_type, chat_id, user_id, msg_type, text,
                truncated, received_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (tenant_id, chat_type, chat_id, user_id) DO UPDATE SET
                msg_type    = excluded.msg_type,
                text        = excluded.text,
                truncated   = excluded.truncated,
                received_at = excluded.received_at,
                updated_at  = excluded.updated_at
             WHERE excluded.received_at >= chat_last_message.received_at
            """,
            (
                tenant_id,
                chat_type,
                chat,
                user,
                str(msg_type or ""),
                stored,
                1 if truncated else 0,
                received_at,
                now,
            ),
        )
        if cursor.rowcount < 1:
            return None
        return {
            "tenant_id": tenant_id,
            "chat_type": chat_type,
            "chat_id": chat,
            "user_id": user,
            "msg_type": str(msg_type or ""),
            "text": stored,
            "truncated": truncated,
            "received_at": received_at,
        }

    def all(self, tx: sqlite3.Connection, tenant_id: str) -> dict[tuple[str, str], dict[str, Any]]:
        """会话键 ``(chat_type, chat_id 或 user_id)`` → 最近消息，供看板一次取完。"""
        rows = tx.execute(
            """
            SELECT chat_type, chat_id, user_id, msg_type, text, truncated, received_at
              FROM chat_last_message
             WHERE tenant_id = ?
            """,
            (tenant_id,),
        ).fetchall()
        result: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            item = dict(row)
            key = str(item["chat_id"] or item["user_id"])
            item["truncated"] = bool(item["truncated"])
            result[(str(item["chat_type"]), key)] = item
        return result
