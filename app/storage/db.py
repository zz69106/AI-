"""本地运行库连接（SQLite + WAL，§4.2.0）。

单机单进程，故用一个长连接；事务一律 ``BEGIN IMMEDIATE``——先拿写锁再读，
避免"读到旧状态再写回"的竞态（一次请求里状态机要读当前态再迁移）。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.errors import AppError


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = self._open()
        return self._conn

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")

    def integrity_check(self) -> tuple[bool, str]:
        rows = self.conn.execute("PRAGMA integrity_check").fetchall()
        detail = "; ".join(str(row[0]) for row in rows)
        return detail == "ok", detail

    def require_integrity(self) -> None:
        ok, detail = self.integrity_check()
        if not ok:
            raise AppError("ARCH-4003", f"本地库完整性自检失败：{detail}", doc_ref="§2.2 验收 8")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
