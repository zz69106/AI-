"""``invoice_task`` 仓储：契约文档 ↔ 数据库行。

映射规则（唯一一份，读写共用）：

- 契约标量字段 → 同名列；布尔存 0/1；金额存整数分；
- 契约对象/数组字段 → ``<field>_json``；
- 身份列 ``corpid / chat_id / chat_type / initiator_user_id`` 来自 ``SessionEvent``，不属契约字段，
  由入参 ``envelope`` 提供（D-10 五元组必落台账，任务侧同源留痕）。

读回时：契约 ``required`` 字段一律出现（允许 null 的按 null 返回），可选项为 null 则省略——
这样产出的字典可以直接喂给 ``contracts.validator``。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Mapping

from contracts.validator import load_schema

ENVELOPE_FIELDS = ("corpid", "chat_id", "chat_type", "initiator_user_id")

_SCALARS: dict[str, str] = {
    "schema_version": "str",
    "task_id": "str",
    "trace_id": "str",
    "event_id": "str",
    "tenant_id": "str",
    "org_id": "str",
    "org_bound_at": "str",
    "org_source": "str",
    "seller_name": "str",
    "seller_tax_no": "str",
    "invoice_type": "str",
    "buyer_name": "str",
    "buyer_tax_no": "str",
    "buyer_address": "str",
    "buyer_bank": "str",
    "buyer_contact": "str",
    "buyer_source": "str",
    "amount_total": "int",
    "tax_total": "int",
    "amount_with_tax": "int",
    "raw_command": "str",
    "parsed_by": "str",
    "model_confidence": "float",
    "redact_applied": "bool",
    "state": "str",
    "lock_key": "str",
    "lock_owner": "str",
    "duplicate_confirmed": "bool",
    "lock_expires_at": "str",
    "degraded": "bool",
    "quote_id": "str",
    "confirm_mode": "str",
    "confirmed_by": "str",
    "confirmed_at": "str",
    "draft_ref": "str",
    "remote_task_file": "str",
    "remote_request_id": "str",
    "submitted_at": "str",
    "invoice_no": "str",
    "invoice_date": "str",
    "pdf_path": "str",
    "ofd_path": "str",
    "xml_path": "str",
    "pdf_sha256": "str",
    "tax_bureau_code": "str",
    "tax_bureau_msg": "str",
    "tax_bureau_msg_sha256": "str",
    "attempt": "int",
    "max_attempt": "int",
    "last_error_code": "str",
    "model_input_hash": "str",
    "model_output_hash": "str",
    "archive_state": "str",
    "created_at": "str",
    "updated_at": "str",
    "terminal_at": "str",
}

_JSON_FIELDS = (
    "org_pending",
    "items",
    "state_history",
    "suspend",
    "reconcile",
    "quote_result",
    "draft_result",
    "submit_result",
    "tool_calls",
    "lifecycle",
    "lifecycle_history",
)

REQUIRED_FIELDS = frozenset(load_schema("invoice_task/1")["required"])


def json_column(field: str) -> str:
    return f"{field}_json"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class TaskRepo:
    def to_row(self, document: Mapping[str, Any], envelope: Mapping[str, Any]) -> dict[str, Any]:
        row: dict[str, Any] = {}
        for field, kind in _SCALARS.items():
            value = document.get(field)
            if kind == "bool":
                value = 0 if value is None else (1 if value else 0)
            elif kind == "int" and value is not None:
                value = int(value)
            elif kind == "float" and value is not None:
                value = float(value)
            row[field] = value
        for field in _JSON_FIELDS:
            value = document.get(field)
            row[json_column(field)] = None if value is None else _dump(value)
        for field in ENVELOPE_FIELDS:
            if field in envelope:      # 身份列只在建单时写；update 不带上，保持不可变
                row[field] = envelope[field]
        return row

    def from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        document: dict[str, Any] = {}
        for field, kind in _SCALARS.items():
            value = row[field]
            if kind == "bool" and value is not None:
                value = bool(value)
            if field in REQUIRED_FIELDS or value is not None:
                document[field] = value
        for field in _JSON_FIELDS:
            raw = row[json_column(field)]
            if raw is not None:
                document[field] = json.loads(raw)
            elif field in REQUIRED_FIELDS:
                document[field] = []
        return document

    def create(self, tx: sqlite3.Connection, document: Mapping[str, Any], envelope: Mapping[str, Any]) -> None:
        row = self.to_row(document, envelope)
        columns = ", ".join(row)
        values = ", ".join(f":{name}" for name in row)
        tx.execute(f"INSERT INTO invoice_task ({columns}) VALUES ({values})", row)

    def update(self, tx: sqlite3.Connection, document: Mapping[str, Any]) -> None:
        row = self.to_row(document, {})
        assignments = ", ".join(f"{name} = :{name}" for name in row)
        row["task_id"] = document["task_id"]
        tx.execute(f"UPDATE invoice_task SET {assignments} WHERE task_id = :task_id", row)

    def load(self, tx: sqlite3.Connection, task_id: str) -> dict[str, Any]:
        row = tx.execute("SELECT * FROM invoice_task WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise LookupError(f"任务不存在：{task_id}")
        return self.from_row(row)

    def by_event(self, tx: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
        row = tx.execute("SELECT * FROM invoice_task WHERE event_id = ?", (event_id,)).fetchone()
        return None if row is None else self.from_row(row)

    def envelope_of(self, tx: sqlite3.Connection, task_id: str) -> dict[str, Any]:
        row = tx.execute(
            "SELECT corpid, chat_id, chat_type, initiator_user_id FROM invoice_task WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"任务不存在：{task_id}")
        return dict(row)

    def pending_org_tasks(
        self, tx: sqlite3.Connection, *, tenant_id: str, user_id: str
    ) -> list[dict[str, Any]]:
        """本人发起的「主体待定」任务，按最近更新排序（单聊取候选用）。

        只按 ``initiator_user_id`` 过滤：单聊没有 chatid，会话隔离靠发起人；
        群里发起、单聊选序号的同一人也能取到自己的任务。
        """
        rows = tx.execute(
            """
            SELECT task_id, chat_id, chat_type, org_pending_json, updated_at, created_at
              FROM invoice_task
             WHERE tenant_id = ? AND initiator_user_id = ? AND state = 'NEED_ORG'
             ORDER BY updated_at DESC, created_at DESC
            """,
            (tenant_id, user_id),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            raw = row["org_pending_json"]
            result.append(
                {
                    "task_id": row["task_id"],
                    "chat_id": row["chat_id"],
                    "chat_type": row["chat_type"],
                    "updated_at": row["updated_at"],
                    "org_pending": json.loads(raw) if raw else {},
                }
            )
        return result

    def next_seq(self, tx: sqlite3.Connection, task_id: str) -> int:
        row = tx.execute(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM state_transition WHERE task_id = ?", (task_id,)
        ).fetchone()
        return int(row["seq"]) + 1

    def insert_transition(
        self,
        tx: sqlite3.Connection,
        *,
        task_id: str,
        seq: int,
        from_state: str | None,
        to_state: str,
        event: str,
        by: str,
        at: str,
        reason: str | None = None,
        evidence_ref: str | None = None,
        applied: int = 0,
    ) -> None:
        tx.execute(
            """
            INSERT INTO state_transition
                (task_id, seq, from_state, to_state, event, by, reason, evidence_ref, at, applied)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, seq, from_state, to_state, event, by, reason, evidence_ref, at, applied),
        )

    def transitions(self, tx: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
        rows = tx.execute(
            "SELECT * FROM state_transition WHERE task_id = ? ORDER BY seq", (task_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    # --- 防重复锁（§3.2.1）---------------------------------------------------

    def active_lock(self, tx: sqlite3.Connection, lock_key: str, now: str) -> dict[str, Any] | None:
        row = tx.execute(
            """
            SELECT * FROM dedup_lock
             WHERE lock_key = ? AND released_at IS NULL AND expires_at > ?
            """,
            (lock_key, now),
        ).fetchone()
        return None if row is None else dict(row)

    def acquire_lock(
        self,
        tx: sqlite3.Connection,
        *,
        lock_key: str,
        task_id: str,
        corpid: str,
        org_id: str,
        lock_owner: str,
        acquired_at: str,
        expires_at: str,
    ) -> None:
        tx.execute(
            """
            INSERT INTO dedup_lock
                (lock_key, task_id, corpid, org_id, lock_owner, acquired_at, expires_at, released_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
            """,
            (lock_key, task_id, corpid, org_id, lock_owner, acquired_at, expires_at),
        )

    def release_lock(self, tx: sqlite3.Connection, lock_key: str, at: str) -> None:
        tx.execute(
            "UPDATE dedup_lock SET released_at = ? WHERE lock_key = ? AND released_at IS NULL",
            (at, lock_key),
        )

    def renew_lock(
        self,
        tx: sqlite3.Connection,
        *,
        lock_key: str,
        task_id: str,
        expires_at: str,
    ) -> int:
        """续期本任务持有的锁（确认可能晚于兑换 5 分钟，不能因为过期就当成新单）。"""
        cursor = tx.execute(
            """
            UPDATE dedup_lock
               SET expires_at = ?
             WHERE lock_key = ? AND task_id = ? AND released_at IS NULL
            """,
            (expires_at, lock_key, task_id),
        )
        return int(cursor.rowcount)

    def blocking_by_lock(
        self,
        tx: sqlite3.Connection,
        *,
        lock_key: str,
        exclude_task_id: str,
    ) -> dict[str, Any] | None:
        """同锁键上是否有「已提交但未落定」或「已成功」的其他任务。

        这些任务再提交一次就是重复开票，因此 confirm 必须在加锁检查阶段直接拒绝。
        """
        row = tx.execute(
            """
            SELECT task_id, state FROM invoice_task
             WHERE lock_key = ? AND task_id <> ?
               AND state IN ('SUBMITTING', 'UNKNOWN', 'SUCCEEDED')
             LIMIT 1
            """,
            (lock_key, exclude_task_id),
        ).fetchone()
        return None if row is None else dict(row)

    def successful_by_lock(self, tx: sqlite3.Connection, lock_key: str) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT task_id, state FROM invoice_task WHERE lock_key = ? AND state = 'SUCCEEDED' LIMIT 1",
            (lock_key,),
        ).fetchone()
        return None if row is None else dict(row)

    def awaiting_confirm(
        self, tx: sqlite3.Connection, *, chat_id: str, initiator_user_id: str
    ) -> list[dict[str, Any]]:
        """本群内、由该发起人发起、正等确认的任务（最近的排前面）。

        群内确认只认发起人，所以查询条件里就带上 ``initiator_user_id``——
        别人的任务根本不会出现在结果里，避免"先查出来再判权"的漏判。
        """
        rows = tx.execute(
            """
            SELECT * FROM invoice_task
             WHERE chat_id = ? AND initiator_user_id = ? AND state = 'AWAIT_CONFIRM'
             ORDER BY updated_at DESC
            """,
            (chat_id, initiator_user_id),
        ).fetchall()
        return [self.from_row(row) for row in rows]

    def list_states(self, tx: sqlite3.Connection, task_ids: Iterable[str]) -> dict[str, str]:
        ids = list(task_ids)
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        rows = tx.execute(f"SELECT task_id, state FROM invoice_task WHERE task_id IN ({marks})", ids).fetchall()
        return {row["task_id"]: row["state"] for row in rows}
