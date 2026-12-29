"""``pending_notify`` 仓储：文件没发出去时的待重发队列（§3.6.2）。

约束：

- 唯一键 ``(task_id, chat_id, user_id)``：同一任务对同一会话只排一条，重复失败不刷屏；
- 只存 ``payload_ref``（已归档 PDF 的相对路径），**不把 PDF 正文或发票内容写进库**；
- 入队/重排都是 UPSERT：文件回传失败一次就把 ``attempts`` +1、更新 ``last_error``，
  投递成功后由投递方显式 ``mark_delivered``（本模块只做队列事实，不猜投递结果）。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping


class PendingNotifyRepo:
    def enqueue(
        self,
        tx: sqlite3.Connection,
        *,
        task_id: str,
        chat_id: str,
        user_id: str,
        payload_ref: str,
        now: str,
        expire_at: str,
        last_error: str | None = None,
    ) -> int:
        """排一条待重发；返回 ``pending_notify.id``。

        已存在同键行时：重置为 ``pending``、``attempts + 1``、更新错误与过期时间。
        不做 ``attempts = 0`` 重置——反复失败要能在看板上看出来。
        """
        tx.execute(
            """
            INSERT INTO pending_notify
                (task_id, chat_id, user_id, payload_ref, created_at, expire_at,
                 attempts, last_error, delivered_at, state)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, NULL, 'pending')
            ON CONFLICT (task_id, chat_id, user_id) DO UPDATE SET
                payload_ref  = excluded.payload_ref,
                expire_at    = excluded.expire_at,
                attempts     = pending_notify.attempts + 1,
                last_error   = excluded.last_error,
                delivered_at = NULL,
                state        = 'pending'
            """,
            (task_id, chat_id, user_id, payload_ref, now, expire_at, last_error),
        )
        row = tx.execute(
            "SELECT id FROM pending_notify WHERE task_id = ? AND chat_id = ? AND user_id = ?",
            (task_id, chat_id, user_id),
        ).fetchone()
        return int(row["id"])

    def mark_delivered(self, tx: sqlite3.Connection, *, pending_id: int, at: str) -> None:
        tx.execute(
            "UPDATE pending_notify SET state = 'delivered', delivered_at = ?, last_error = NULL"
            " WHERE id = ?",
            (at, pending_id),
        )

    def get(self, tx: sqlite3.Connection, pending_id: int) -> dict[str, Any] | None:
        row = tx.execute("SELECT * FROM pending_notify WHERE id = ?", (pending_id,)).fetchone()
        return None if row is None else dict(row)

    def pending(
        self, tx: sqlite3.Connection, *, limit: int = 50, now: str | None = None
    ) -> list[dict[str, Any]]:
        """取待重发队列（按入队顺序）；``now`` 给了就过滤掉已过期的行。"""
        if now is None:
            rows = tx.execute(
                "SELECT * FROM pending_notify WHERE state = 'pending' ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
        else:
            rows = tx.execute(
                "SELECT * FROM pending_notify"
                " WHERE state = 'pending' AND expire_at > ? ORDER BY id LIMIT ?",
                (now, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def view(row: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "id": row.get("id"),
            "task_id": row.get("task_id"),
            "chat_id": row.get("chat_id"),
            "user_id": row.get("user_id"),
            "payload_ref": row.get("payload_ref"),
            "attempts": row.get("attempts"),
            "last_error": row.get("last_error"),
            "state": row.get("state"),
        }
