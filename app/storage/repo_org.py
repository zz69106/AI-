"""机构主体清单与授权（D-13 / §2.6）。

`org_id` 只允许来自点选凭证的兑换结果；清单本身是"能兑换哪些主体"的唯一真值，
由本机管理页维护（骨架只提供读写原语，页面属 M2/M5）。
"""

from __future__ import annotations

import sqlite3
from typing import Any


class OrgRepo:
    def upsert(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        org_id: str,
        seller_name: str,
        seller_tax_no: str,
        default_invoice_type: str | None,
        now: str,
    ) -> None:
        tx.execute(
            """
            INSERT INTO org_catalog
                (tenant_id, org_id, seller_name, seller_tax_no, default_invoice_type, status, updated_at)
            VALUES (?, ?, ?, ?, ?, 'active', ?)
            ON CONFLICT (tenant_id, org_id) DO UPDATE SET
                seller_name = excluded.seller_name,
                seller_tax_no = excluded.seller_tax_no,
                default_invoice_type = excluded.default_invoice_type,
                status = 'active',
                updated_at = excluded.updated_at
            """,
            (tenant_id, org_id, seller_name, seller_tax_no, default_invoice_type, now),
        )

    def get(self, tx: sqlite3.Connection, tenant_id: str, org_id: str) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT * FROM org_catalog WHERE tenant_id = ? AND org_id = ? AND status = 'active'",
            (tenant_id, org_id),
        ).fetchone()
        return None if row is None else dict(row)

    def catalog(self, tx: sqlite3.Connection, tenant_id: str) -> dict[str, list[str]]:
        """契约校验用的 ``{tenant_id: [org_id, ...]}``（INV-2004 跨机构判定）。"""
        rows = tx.execute(
            "SELECT org_id FROM org_catalog WHERE tenant_id = ? AND status = 'active' ORDER BY org_id",
            (tenant_id,),
        ).fetchall()
        return {tenant_id: [row["org_id"] for row in rows]}
