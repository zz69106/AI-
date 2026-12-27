"""主体点选凭证仓储（§3.7）。

「一次性」靠 ``UPDATE ... WHERE state='issued' AND expire_at > now`` 的条件更新实现，
不靠"先查再改"——并发兑换只有一条能成功（其余 rowcount=0 → INV-2003）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping

from app.errors import AppError

_COLUMNS = (
    "ticket_id",
    "schema_version",
    "user_id",
    "task_ref",
    "org_id",
    "tenant_id",
    "issued_at",
    "expire_at",
    "state",
    "issued_by",
    "redeemed_at",
    "redeemed_by",
    "redeem_mode",
    "proxy_reason",
    "task_digest_json",
    "source",
    "chat_id_at_issue",
    "reissue_count",
    "created_at",
    "updated_at",
)


def _to_row(ticket: Mapping[str, Any], *, reissue_count: int, now: str) -> dict[str, Any]:
    row = {name: ticket.get(name) for name in _COLUMNS}
    row["task_digest_json"] = json.dumps(ticket["task_digest"], ensure_ascii=False, separators=(",", ":"))
    row["schema_version"] = ticket.get("schema_version", "org_select_ticket/1")
    row["reissue_count"] = reissue_count
    row["created_at"] = now
    row["updated_at"] = now
    return row


class TicketRepo:
    def issue(self, tx: sqlite3.Connection, ticket: Mapping[str, Any], *, now: str) -> None:
        previous = tx.execute(
            "SELECT COALESCE(MAX(reissue_count), -1) AS last FROM org_select_ticket WHERE task_ref = ?",
            (ticket["task_ref"],),
        ).fetchone()
        reissue_count = int(previous["last"]) + 1
        # §3.7 规则 9：同一 task_ref 的旧 issued 票置 revoked，以新票为准
        tx.execute(
            "UPDATE org_select_ticket SET state = 'revoked', updated_at = ? WHERE task_ref = ? AND state = 'issued'",
            (now, ticket["task_ref"]),
        )
        row = _to_row(ticket, reissue_count=reissue_count, now=now)
        columns = ", ".join(row)
        values = ", ".join(f":{name}" for name in row)
        tx.execute(f"INSERT INTO org_select_ticket ({columns}) VALUES ({values})", row)

    def load(self, tx: sqlite3.Connection, ticket_id: str) -> dict[str, Any]:
        row = tx.execute("SELECT * FROM org_select_ticket WHERE ticket_id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise AppError("INV-2003", f"点选凭证不存在：{ticket_id}", doc_ref="§3.7")
        return self.from_row(row)

    def from_row(self, row: sqlite3.Row) -> dict[str, Any]:
        ticket = {name: row[name] for name in _COLUMNS}
        ticket["task_digest"] = json.loads(ticket.pop("task_digest_json"))
        ticket["reissue_count"] = row["reissue_count"]
        return ticket

    def redeem(
        self,
        tx: sqlite3.Connection,
        ticket_id: str,
        *,
        redeemed_by: str,
        redeem_mode: str,
        proxy_reason: str | None,
        now: str,
    ) -> bool:
        cursor = tx.execute(
            """
            UPDATE org_select_ticket
               SET state = 'redeemed', redeemed_at = ?, redeemed_by = ?,
                   redeem_mode = ?, proxy_reason = ?, updated_at = ?
             WHERE ticket_id = ? AND state = 'issued' AND expire_at > ?
            """,
            (now, redeemed_by, redeem_mode, proxy_reason, now, ticket_id, now),
        )
        return cursor.rowcount == 1

    def revoke(self, tx: sqlite3.Connection, ticket_id: str, *, now: str) -> None:
        tx.execute(
            "UPDATE org_select_ticket SET state = 'revoked', updated_at = ? WHERE ticket_id = ? AND state = 'issued'",
            (now, ticket_id),
        )

    def expire_due(self, tx: sqlite3.Connection, *, now: str) -> int:
        cursor = tx.execute(
            "UPDATE org_select_ticket SET state = 'expired', updated_at = ? WHERE state = 'issued' AND expire_at <= ?",
            (now, now),
        )
        return cursor.rowcount
