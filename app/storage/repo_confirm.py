"""群内确认的「二次确认」窗口仓储（``confirm_intent``）。

设计意图：第一次「确认开票」只**上膛**（arm），窗口内第二次同样的口令才真正提交。
这样做把"手滑发一句"和"真要开票"区分开，而窗口本身落库，重启进程也不会丢。

只存 ``task_id / chat_id / user_id / 时间``，不存口令、税号或金额。
"""

from __future__ import annotations

import sqlite3
from typing import Any


class ConfirmIntentRepo:
    def arm(
        self,
        tx: sqlite3.Connection,
        *,
        task_id: str,
        chat_id: str,
        user_id: str,
        armed_at: str,
        expire_at: str,
        now: str,
    ) -> None:
        """上膛；同一任务重复上膛只刷新窗口与次数，不产生第二行。"""
        tx.execute(
            """
            INSERT INTO confirm_intent
                (task_id, chat_id, user_id, armed_at, expire_at, attempts, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT (task_id) DO UPDATE SET
                chat_id    = excluded.chat_id,
                user_id    = excluded.user_id,
                armed_at   = excluded.armed_at,
                expire_at  = excluded.expire_at,
                attempts   = confirm_intent.attempts + 1,
                updated_at = excluded.updated_at
            """,
            (task_id, chat_id, user_id, armed_at, expire_at, now, now),
        )

    def get(self, tx: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT * FROM confirm_intent WHERE task_id = ?", (task_id,)
        ).fetchone()
        return None if row is None else dict(row)

    def clear(self, tx: sqlite3.Connection, task_id: str) -> None:
        tx.execute("DELETE FROM confirm_intent WHERE task_id = ?", (task_id,))

    def clear_for_chat_user(self, tx: sqlite3.Connection, *, chat_id: str, user_id: str) -> int:
        cursor = tx.execute(
            "DELETE FROM confirm_intent WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        )
        return int(cursor.rowcount)

    def purge_expired(self, tx: sqlite3.Connection, now: str) -> int:
        cursor = tx.execute("DELETE FROM confirm_intent WHERE expire_at <= ?", (now,))
        return int(cursor.rowcount)
