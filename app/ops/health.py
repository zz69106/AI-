"""启动闸门与健康快照（§2.2 验收 8 / §3.6.3）。

三件事：

1. **磁盘**：< ``disk_min_free_pct`` 拒新单（``ARCH-4002``），< ``disk_warn_pct`` 只告警；
2. **完整性**：``PRAGMA integrity_check`` 失败 → 拒新单（``ARCH-4003``）；
3. **备份新鲜度**：三段式（提示 / 双人确认 / 冻结新增开单），受 ``backup_enforced`` 开关控制
   ——M1 阶段备份子系统尚未交付，开关默认关闭；M2 起打开，行为即与路线图一致。

注意：闸门只关「新增开单」，**不停进程**（查询、对账、看板照常）。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from app.clock import Clock, iso
from app.storage.db import Database
from app.storage.repo_health import HealthRepo


@dataclass(frozen=True)
class HealthReport:
    disk_free_pct: float
    disk_free_bytes_by_volume: dict[str, int]
    integrity_ok: bool
    integrity_detail: str
    backup_stage: str
    backup_age_days: int | None
    accept_new_orders: bool
    blockers: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "disk_free_pct": round(self.disk_free_pct, 2),
            "integrity_ok": self.integrity_ok,
            "backup_stage": self.backup_stage,
            "backup_age_days": self.backup_age_days,
            "accept_new_orders": self.accept_new_orders,
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
        }


def _volume_usage(path: Path) -> tuple[float, int]:
    path.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(path)
    return usage.free / usage.total * 100, usage.free


def startup_check(
    *,
    db: Database,
    health: HealthRepo,
    settings,
    clock: Clock,
) -> HealthReport:
    now = iso(clock.now())
    volumes: dict[str, int] = {}
    pcts: list[float] = []
    for path in (settings.runtime_db_path.parent, settings.archive_path):
        pct, free = _volume_usage(path)
        volumes[str(path)] = free
        pcts.append(pct)
    disk_free_pct = min(pcts)

    integrity_ok, integrity_detail = db.integrity_check()

    blockers: list[str] = []
    warnings: list[str] = []
    if disk_free_pct < settings.disk_min_free_pct:
        blockers.append("ARCH-4002")
    elif disk_free_pct < settings.disk_warn_pct:
        warnings.append("ARCH-4002")
    if not integrity_ok:
        blockers.append("ARCH-4003")

    with db.transaction() as tx:
        backup_enforced = health.flag(tx, "backup_enforced", "0") == "1"
        stage, age = health.backup_stage(tx, now, freeze_after_days=settings.backup_freeze_after_days)
    if backup_enforced:
        if stage == "frozen":
            blockers.append("ARCH-4005")
        elif stage in ("prompt", "dual_confirm"):
            warnings.append("ARCH-4005")
    elif stage == "frozen":
        warnings.append("BACKUP_NOT_ENFORCED")

    accept = not blockers

    with db.transaction() as tx:
        latest = health.latest_backup(tx)
        health.record_snapshot(
            tx,
            snapshot_at=now,
            mode="normal",
            disk_free_pct=disk_free_pct,
            disk_free_bytes_by_volume=volumes,
            integrity_check_at=now,
            integrity_ok=integrity_ok,
            last_backup_at=latest["finished_at"] if latest else None,
            backup_age_days=age,
            consecutive_backup_fail_days=0 if stage in ("fresh", "prompt", "dual_confirm") else age or 0,
        )
        if health.flag(tx, "accept_new_orders", "1") != ("1" if accept else "0"):
            health.set_flag(tx, "accept_new_orders", "1" if accept else "0", by="health", at=now)

    return HealthReport(
        disk_free_pct=disk_free_pct,
        disk_free_bytes_by_volume=volumes,
        integrity_ok=integrity_ok,
        integrity_detail=integrity_detail,
        backup_stage=stage,
        backup_age_days=age,
        accept_new_orders=accept,
        blockers=tuple(blockers),
        warnings=tuple(warnings),
    )
