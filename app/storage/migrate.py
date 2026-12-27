"""迁移执行器：按文件名顺序跑 ``migrations/*.sql``，记录版本与校验和。

一条迁移一个事务（脚本内显式 BEGIN/COMMIT），失败即整体回滚，不留半套表。
已应用的迁移若校验和不符 → 直接拒绝启动，避免"库结构和代码对不上还继续跑"。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from app.clock import iso, SystemClock
from app.errors import AppError
from app.storage.db import Database

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _version_of(path: Path) -> str:
    return path.stem.split("_", 1)[0]


def _checksum(sql: str) -> str:
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()


def apply_migrations(db: Database, *, directory: Path | None = None, clock=None) -> list[str]:
    folder = directory or MIGRATIONS_DIR
    applied: list[str] = []
    now = iso((clock or SystemClock()).now())

    with db.transaction() as tx:
        tx.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    TEXT PRIMARY KEY,
                checksum   TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        known = {
            row["version"]: row["checksum"]
            for row in tx.execute("SELECT version, checksum FROM schema_migrations")
        }

    for path in sorted(folder.glob("*.sql")):
        version = _version_of(path)
        sql = path.read_text(encoding="utf-8")
        checksum = _checksum(sql)
        if version in known:
            if known[version] != checksum:
                raise AppError(
                    "ARCH-4004",
                    f"迁移 {version} 校验和不符：库与代码不一致，拒绝启动",
                    doc_ref="§4.2.3③",
                )
            continue
        # 迁移脚本自带 BEGIN/COMMIT；这里只负责把版本行写在同一事务里。
        db.conn.executescript(
            f"BEGIN IMMEDIATE;\n{sql}\n"
            f"INSERT INTO schema_migrations (version, checksum, applied_at)\n"
            f"VALUES ('{version}', '{checksum}', '{now}');\nCOMMIT;"
        )
        applied.append(version)

    return applied
