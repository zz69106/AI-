"""入站台账 + 审计。

- ``msg_ledger``：每条入站消息一行，``event_id`` 主键即幂等键（重投 10 次只有 1 行、1 个任务）。
- ``audit_event``：只记 ``msgid`` + 车道 + 工具分类 + 结果码（D-17），**不写对话正文**。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping


class LedgerRepo:
    def record(
        self,
        tx: sqlite3.Connection,
        event: Mapping[str, Any],
        *,
        lane: str | None,
        decision: str,
        decision_code: str | None,
        text: str | None,
        text_sha256: str | None,
        task_id: str | None,
        now: str,
    ) -> bool:
        """返回 False 表示 ``event_id`` 已存在（重投）。"""
        cursor = tx.execute(
            """
            INSERT INTO msg_ledger (
                event_id, trace_id, corpid, agent_id, chat_id, chat_type, chat_name,
                user_id, user_name, msg_type, source, idempotency_key, raw_hash,
                text, text_sha256, lane, decision, decision_code, task_id,
                reply_state, received_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (event_id) DO NOTHING
            """,
            (
                event["event_id"],
                event["trace_id"],
                event["corpid"],
                event.get("agent_id"),
                event["chat_id"],
                event["chat_type"],
                event.get("chat_name"),
                event["user_id"],
                event.get("user_name"),
                event["msg_type"],
                event["source"],
                event["idempotency_key"],
                event["raw_hash"],
                text,
                text_sha256,
                lane,
                decision,
                decision_code,
                task_id,
                "pending",
                event["received_at"],
                now,
            ),
        )
        return cursor.rowcount == 1

    def by_event(self, tx: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
        row = tx.execute("SELECT * FROM msg_ledger WHERE event_id = ?", (event_id,)).fetchone()
        return None if row is None else dict(row)

    def attach_task(self, tx: sqlite3.Connection, event_id: str, task_id: str, *, lane: str) -> None:
        tx.execute(
            "UPDATE msg_ledger SET task_id = ?, lane = ? WHERE event_id = ?", (task_id, lane, event_id)
        )

    def set_reply_state(self, tx: sqlite3.Connection, event_id: str, reply_state: str) -> None:
        tx.execute("UPDATE msg_ledger SET reply_state = ? WHERE event_id = ?", (reply_state, event_id))

    def audit(
        self,
        tx: sqlite3.Connection,
        *,
        at: str,
        actor: str,
        action: str,
        outcome: str,
        trace_id: str | None = None,
        task_id: str | None = None,
        event_id: str | None = None,
        corpid: str | None = None,
        chat_id: str | None = None,
        user_id: str | None = None,
        lane: str | None = None,
        object_type: str | None = None,
        object_id: str | None = None,
        error_code: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        tx.execute(
            """
            INSERT INTO audit_event (
                at, trace_id, task_id, event_id, corpid, chat_id, user_id, lane,
                actor, action, object_type, object_id, outcome, error_code, detail_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                at,
                trace_id,
                task_id,
                event_id,
                corpid,
                chat_id,
                user_id,
                lane,
                actor,
                action,
                object_type,
                object_id,
                outcome,
                error_code,
                None if detail is None else json.dumps(detail, ensure_ascii=False, separators=(",", ":")),
            ),
        )

    def audit_trail(self, tx: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
        rows = tx.execute(
            "SELECT * FROM audit_event WHERE task_id = ? ORDER BY id", (task_id,)
        ).fetchall()
        return [dict(row) for row in rows]
