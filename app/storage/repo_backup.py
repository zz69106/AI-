"""``backup_run`` 仓储：每次备份运行一行（增量 / 全量 / 离线副本）。

``target_ref`` 存引用名、``artifact_rel_path`` 存相对介质根的路径，
两者都不落绝对路径；密钥不在这里出现（只走 ``*_ref``）。
"""

from __future__ import annotations

import sqlite3
from typing import Any


class BackupRepo:
    def start(
        self,
        tx: sqlite3.Connection,
        *,
        kind: str,
        started_at: str,
        target_ref: str,
    ) -> int:
        cursor = tx.execute(
            """
            INSERT INTO backup_run (kind, started_at, status, target_ref)
            VALUES (?, ?, 'running', ?)
            """,
            (kind, started_at, target_ref),
        )
        return int(cursor.lastrowid)

    def finish(
        self,
        tx: sqlite3.Connection,
        run_id: int,
        *,
        finished_at: str,
        status: str,
        bytes: int | None = None,
        encrypted: int | None = None,
        verify_ok: int | None = None,
        error_code: str | None = None,
        artifact_sha256: str | None = None,
        artifact_rel_path: str | None = None,
    ) -> None:
        tx.execute(
            """
            UPDATE backup_run
               SET finished_at = ?, status = ?, bytes = ?, encrypted = ?, verify_ok = ?,
                   error_code = ?, artifact_sha256 = ?, artifact_rel_path = ?
             WHERE id = ?
            """,
            (
                finished_at,
                status,
                bytes,
                encrypted,
                verify_ok,
                error_code,
                artifact_sha256,
                artifact_rel_path,
                run_id,
            ),
        )

    def get(self, tx: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
        row = tx.execute("SELECT * FROM backup_run WHERE id = ?", (run_id,)).fetchone()
        return None if row is None else dict(row)

    def latest_success(self, tx: sqlite3.Connection) -> dict[str, Any] | None:
        row = tx.execute(
            """
            SELECT * FROM backup_run
             WHERE status = 'ok' AND verify_ok = 1 AND artifact_rel_path IS NOT NULL
             ORDER BY finished_at DESC, id DESC LIMIT 1
            """
        ).fetchone()
        return None if row is None else dict(row)

    def latest_verified_at(self, tx: sqlite3.Connection) -> str | None:
        row = tx.execute(
            """
            SELECT finished_at FROM backup_run
             WHERE status = 'ok' AND verify_ok = 1
             ORDER BY finished_at DESC, id DESC LIMIT 1
            """
        ).fetchone()
        return None if row is None or row["finished_at"] is None else str(row["finished_at"])

    def recent(self, tx: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
        rows = tx.execute(
            "SELECT * FROM backup_run ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]
