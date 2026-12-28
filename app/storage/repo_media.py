"""``media_cache`` 仓储：``task_id + pdf_sha256`` → 企微 ``media_id``。

缓存口径：

- 键是 ``(task_id, pdf_sha256)``，不是文件名——同一任务重发同一份 PDF 必然命中，
  内容一旦变化（哈希不同）就重新上传，不会把旧票发给客户；
- ``expires_at`` 由投递服务按 TTL 写入：官方注释称 media_id 3 天有效（未真机确认），
  读到过期行一律当未命中，让调用方重新上传覆盖同一主键；
- 只存索引信息，不存 PDF 正文（正文仍只在本地存档）。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping


class MediaCacheRepo:
    def get(
        self, tx: sqlite3.Connection, *, task_id: str, pdf_sha256: str, now: str
    ) -> dict[str, Any] | None:
        """取未过期的缓存行；``expires_at <= now`` 视为未命中。"""
        row = tx.execute(
            """
            SELECT * FROM media_cache
             WHERE task_id = ? AND pdf_sha256 = ? AND expires_at > ?
            """,
            (task_id, pdf_sha256, now),
        ).fetchone()
        return None if row is None else dict(row)

    def upsert(
        self,
        tx: sqlite3.Connection,
        *,
        task_id: str,
        pdf_sha256: str,
        media_id: str,
        upload_id: str | None,
        file_name: str,
        file_size: int,
        media_type: str,
        created_at: str,
        expires_at: str,
        now: str,
    ) -> None:
        tx.execute(
            """
            INSERT INTO media_cache
                (task_id, pdf_sha256, media_id, upload_id, file_name, file_size,
                 media_type, created_at, expires_at, last_used_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (task_id, pdf_sha256) DO UPDATE SET
                media_id     = excluded.media_id,
                upload_id    = excluded.upload_id,
                file_name    = excluded.file_name,
                file_size    = excluded.file_size,
                media_type   = excluded.media_type,
                created_at   = excluded.created_at,
                expires_at   = excluded.expires_at,
                last_used_at = excluded.last_used_at
            """,
            (
                task_id,
                pdf_sha256,
                media_id,
                upload_id,
                file_name,
                file_size,
                media_type,
                created_at,
                expires_at,
                now,
            ),
        )

    def touch(self, tx: sqlite3.Connection, *, task_id: str, pdf_sha256: str, now: str) -> None:
        tx.execute(
            "UPDATE media_cache SET last_used_at = ? WHERE task_id = ? AND pdf_sha256 = ?",
            (now, task_id, pdf_sha256),
        )

    def purge_expired(self, tx: sqlite3.Connection, *, now: str) -> int:
        cursor = tx.execute("DELETE FROM media_cache WHERE expires_at <= ?", (now,))
        return int(cursor.rowcount)

    def count(self, tx: sqlite3.Connection) -> int:
        row = tx.execute("SELECT COUNT(*) AS n FROM media_cache").fetchone()
        return int(row["n"])

    @staticmethod
    def view(row: Mapping[str, Any]) -> dict[str, Any]:
        """给日志/自检用的脱敏视图（media_id 只保留前缀）。"""
        media_id = str(row.get("media_id") or "")
        return {
            "task_id": row.get("task_id"),
            "pdf_sha256": row.get("pdf_sha256"),
            "media_id_prefix": media_id[:6] + "***" if media_id else "",
            "file_name": row.get("file_name"),
            "file_size": row.get("file_size"),
            "created_at": row.get("created_at"),
            "expires_at": row.get("expires_at"),
        }
