"""``archive_object`` 仓储：库里只存索引与哈希，产物正文在文件系统（§4.2.0）。

``rel_path`` 一律相对 ``storage.local_archive.path``，不存绝对路径；
``(task_id, kind, rel_path)`` 唯一，重跑同一任务不可能"悄悄多一条"。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Mapping


class ArchiveRepo:
    def insert_object(
        self,
        tx: sqlite3.Connection,
        *,
        task_id: str,
        kind: str,
        rel_path: str,
        archive_state: str,
        sha256: str | None,
        bytes: int | None,
        written_at: str | None,
        verified_at: str | None = None,
    ) -> None:
        tx.execute(
            """
            INSERT INTO archive_object
                (task_id, kind, rel_path, sha256, bytes, archive_state, written_at, verified_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, kind, rel_path, sha256, bytes, archive_state, written_at, verified_at),
        )

    def objects(self, tx: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
        rows = tx.execute(
            "SELECT * FROM archive_object WHERE task_id = ? ORDER BY kind", (task_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def archived_rels(self, tx: sqlite3.Connection, task_ids: Iterable[str]) -> dict[str, set[str]]:
        ids = list(task_ids)
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        rows = tx.execute(
            f"""
            SELECT task_id, rel_path FROM archive_object
             WHERE archive_state = 'ARCHIVED' AND task_id IN ({marks})
            """,
            ids,
        ).fetchall()
        result: dict[str, set[str]] = {task_id: set() for task_id in ids}
        for row in rows:
            result[row["task_id"]].add(row["rel_path"])
        return result

    def archive_rels(self, tx: sqlite3.Connection) -> list[Mapping[str, Any]]:
        rows = tx.execute(
            """
            SELECT task_id, kind, rel_path, sha256, bytes, written_at
              FROM archive_object WHERE archive_state = 'ARCHIVED'
             ORDER BY rel_path
            """
        ).fetchall()
        return [dict(row) for row in rows]
