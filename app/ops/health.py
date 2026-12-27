"""启动闸门与健康快照（§2.2 验收 8 / §3.6.3 / S3）。

三件事：

1. **磁盘**：< ``disk_min_free_pct`` 拒新单（``ARCH-4002``），< ``disk_warn_pct`` 只告警；
   两种情况都会把告警写进 ``health_snapshot.alerts_json``（S3：低于阈值产生健康告警）；
2. **完整性**：``PRAGMA integrity_check`` 失败 → 拒新单（``ARCH-4003``）；
3. **备份新鲜度**：三段式（提示 / 双人确认 / 冻结新增开单），受 ``backup_enforced`` 开关控制
   ——S3 只交付备份工具，开关保持关闭，**不强制阻断开票**；备份密钥取不到只告警。

快照里同时记录 ``last_verified_readable_at``（最近一次"写后回读校验通过"的备份），
以及 ``backup_key_ok``，供看板/告警使用。

注意：闸门只关「新增开单」，**不停进程**（查询、对账、看板照常）。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from app.clock import Clock, iso
from app.errors import AppError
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
    last_verified_readable_at: str | None = None
    alerts: tuple[Mapping[str, Any], ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, object]:
        return {
            "disk_free_pct": round(self.disk_free_pct, 2),
            "integrity_ok": self.integrity_ok,
            "backup_stage": self.backup_stage,
            "backup_age_days": self.backup_age_days,
            "last_verified_readable_at": self.last_verified_readable_at,
            "accept_new_orders": self.accept_new_orders,
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
            "alerts": [dict(alert) for alert in self.alerts],
        }


def _volume_usage(path: Path) -> tuple[float, int]:
    path.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(path)
    return usage.free / usage.total * 100, usage.free


def _alert(code: str, severity: str, detail: str) -> dict[str, str]:
    return {"code": code, "severity": severity, "detail": detail}


def startup_check(
    *,
    db: Database,
    health: HealthRepo,
    settings,
    clock: Clock,
    provider: Any | None = None,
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
    alerts: list[dict[str, str]] = []
    if disk_free_pct < settings.disk_min_free_pct:
        blockers.append("ARCH-4002")
        alerts.append(
            _alert(
                "ARCH-4002",
                "block",
                f"磁盘可用 {disk_free_pct:.2f}% 低于最小阈值 {settings.disk_min_free_pct}%，拒新单",
            )
        )
    elif disk_free_pct < settings.disk_warn_pct:
        warnings.append("ARCH-4002")
        alerts.append(
            _alert(
                "ARCH-4002",
                "warn",
                f"磁盘可用 {disk_free_pct:.2f}% 低于告警阈值 {settings.disk_warn_pct}%",
            )
        )
    if not integrity_ok:
        blockers.append("ARCH-4003")
        alerts.append(_alert("ARCH-4003", "block", "本地库 integrity_check 未通过"))

    backup_key_ok: bool | None = None
    if settings.backup_enabled:
        backup_key_ok = _backup_key_available(provider, settings.backup_key_ref)
        if not backup_key_ok:
            warnings.append("BACKUP_KEY_UNAVAILABLE")
            alerts.append(
                _alert(
                    "BACKUP_KEY_UNAVAILABLE",
                    "warn",
                    f"备份密钥引用 {settings.backup_key_ref!r} 当前不可解析，备份会失败（不阻断开票）",
                )
            )

    with db.transaction() as tx:
        backup_enforced = health.flag(tx, "backup_enforced", "0") == "1"
        stage, age = health.backup_stage(tx, now, freeze_after_days=settings.backup_freeze_after_days)
        verified_at = health.last_verified_readable_at(tx)
    if backup_enforced:
        if stage == "frozen":
            blockers.append("ARCH-4005")
            alerts.append(_alert("ARCH-4005", "block", "备份新鲜度已超冻结阈值，且 backup_enforced=1"))
        elif stage in ("prompt", "dual_confirm"):
            warnings.append("ARCH-4005")
            alerts.append(_alert("ARCH-4005", "warn", f"备份新鲜度进入 {stage} 阶段"))
    elif stage == "frozen":
        warnings.append("BACKUP_NOT_ENFORCED")
        alerts.append(
            _alert("BACKUP_NOT_ENFORCED", "warn", "备份已超冻结阈值，但 backup_enforced=0（S3 不阻断开票）")
        )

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
            last_verified_readable_at=verified_at,
            backup_key_ok=backup_key_ok,
            alerts=alerts,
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
        last_verified_readable_at=verified_at,
        alerts=tuple(alerts),
    )


def _backup_key_available(provider: Any | None, ref: str) -> bool:
    if provider is None:
        return False
    try:
        return bool(provider.get(ref))
    except AppError:
        return False
