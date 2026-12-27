"""备份新鲜度、健康快照与运行开关（§4.2.3 / §3.6.3 / §2.2 验收 8）。

备份新鲜度是**三段式**：1–7 天提示、7–14 天需另一名确认人、≥14 天冻结新增开单。
骨架只算"到哪一段"和"是否冻结"，人工确认流程属 M2。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping, Sequence

from app.clock import parse_iso

PROMPT_DAYS = 1
DUAL_CONFIRM_DAYS = 7


class HealthRepo:
    def latest_backup(self, tx: sqlite3.Connection) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT * FROM backup_run WHERE status = 'ok' ORDER BY finished_at DESC LIMIT 1"
        ).fetchone()
        return None if row is None else dict(row)

    def last_verified_readable_at(self, tx: sqlite3.Connection) -> str | None:
        """最近一次"写后回读校验通过"的备份完成时间（§4.2.3）。"""
        row = tx.execute(
            """
            SELECT finished_at FROM backup_run
             WHERE status = 'ok' AND verify_ok = 1 AND finished_at IS NOT NULL
             ORDER BY finished_at DESC, id DESC LIMIT 1
            """
        ).fetchone()
        return None if row is None else str(row["finished_at"])

    def backup_age_days(self, tx: sqlite3.Connection, now_iso: str) -> int | None:
        latest = self.latest_backup(tx)
        if latest is None or not latest.get("finished_at"):
            return None
        delta = parse_iso(now_iso) - parse_iso(latest["finished_at"])
        return max(delta.days, 0)

    def backup_stage(self, tx: sqlite3.Connection, now_iso: str, *, freeze_after_days: int) -> tuple[str, int | None]:
        """返回 ``(阶段, 天数)``：``fresh`` / ``prompt`` / ``dual_confirm`` / ``frozen``。"""
        age = self.backup_age_days(tx, now_iso)
        if age is None:
            return "frozen", None
        if age >= freeze_after_days:
            return "frozen", age
        if age >= DUAL_CONFIRM_DAYS:
            return "dual_confirm", age
        if age >= PROMPT_DAYS:
            return "prompt", age
        return "fresh", age

    def record_snapshot(
        self,
        tx: sqlite3.Connection,
        *,
        snapshot_at: str,
        mode: str,
        disk_free_pct: float | None,
        disk_free_bytes_by_volume: dict[str, int] | None,
        integrity_check_at: str | None,
        integrity_ok: bool | None,
        last_backup_at: str | None,
        backup_age_days: int | None,
        consecutive_backup_fail_days: int,
        last_offline_copy_at: str | None = None,
        last_verified_readable_at: str | None = None,
        backup_key_ok: bool | None = None,
        alerts: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        tx.execute(
            """
            INSERT INTO health_snapshot (
                snapshot_at, mode, disk_free_pct, disk_free_bytes_by_volume, integrity_check_at,
                integrity_ok, last_backup_at, backup_age_days, consecutive_backup_fail_days,
                last_offline_copy_at, last_verified_readable_at, backup_key_ok, alert_last_delivered_at,
                alerts_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                snapshot_at,
                mode,
                disk_free_pct,
                None if disk_free_bytes_by_volume is None
                else json.dumps(disk_free_bytes_by_volume, ensure_ascii=False, sort_keys=True),
                integrity_check_at,
                None if integrity_ok is None else (1 if integrity_ok else 0),
                last_backup_at,
                backup_age_days,
                consecutive_backup_fail_days,
                last_offline_copy_at,
                last_verified_readable_at,
                None if backup_key_ok is None else (1 if backup_key_ok else 0),
                None if alerts is None else json.dumps(list(alerts), ensure_ascii=False, sort_keys=True),
            ),
        )

    def latest_snapshot(self, tx: sqlite3.Connection) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT * FROM health_snapshot ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        snapshot = dict(row)
        raw = snapshot.get("alerts_json")
        snapshot["alerts"] = [] if raw is None else json.loads(raw)
        return snapshot

    # --- 运行开关（回退用）--------------------------------------------------

    def flag(self, tx: sqlite3.Connection, name: str, default: str = "") -> str:
        row = tx.execute("SELECT value FROM runtime_flag WHERE name = ?", (name,)).fetchone()
        return default if row is None else str(row["value"])

    def set_flag(self, tx: sqlite3.Connection, name: str, value: str, *, by: str, at: str) -> None:
        tx.execute(
            """
            INSERT INTO runtime_flag (name, value, updated_at, updated_by) VALUES (?, ?, ?, ?)
            ON CONFLICT (name) DO UPDATE SET value = excluded.value,
                updated_at = excluded.updated_at, updated_by = excluded.updated_by
            """,
            (name, value, at, by),
        )
