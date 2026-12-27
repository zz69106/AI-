"""S3 容量告警写进 health_snapshot、备份开关不阻断开票、恢复对账入口留桩。"""

from __future__ import annotations

import pytest

from app.errors import AppError
from app.main import boot
from app.ops.restore import reconcile_after_restore
from tests.skeleton_support import clock, make_app, write_config


def _disk_patch(document):
    """把告警阈值调到必然触发（容量阈值必须与 ops.alert 同值，契约会交叉校验）。"""
    document["storage"]["capacity"]["disk_min_free_pct"] = 1
    document["storage"]["capacity"]["disk_warn_pct"] = 99
    document["ops"]["alert"]["disk_block_pct"] = 1
    document["ops"]["alert"]["disk_warn_pct"] = 99


def test_disk_below_warn_pct_writes_alert_into_health_snapshot(tmp_path):
    app = make_app(tmp_path, patch=_disk_patch)
    try:
        with app.db.transaction() as tx:
            snapshot = app.health.latest_snapshot(tx)
            flags = {row["name"]: row["value"] for row in tx.execute("SELECT name, value FROM runtime_flag")}

        assert app.report.disk_free_pct < 99
        assert "ARCH-4002" in app.report.warnings
        disk_alerts = [a for a in app.report.alerts if a["code"] == "ARCH-4002"]
        assert disk_alerts and disk_alerts[0]["severity"] == "warn"

        assert snapshot["disk_free_pct"] is not None and snapshot["disk_free_pct"] < 99
        stored = [a for a in snapshot["alerts"] if a["code"] == "ARCH-4002"]
        assert stored and stored[0]["severity"] == "warn"
        assert "99%" in stored[0]["detail"]

        # 只是告警：不关接单开关
        assert app.report.accept_new_orders is True
        assert flags["accept_new_orders"] == "1"
        assert flags["backup_enforced"] == "0"
    finally:
        app.close()


def test_backup_enforced_stays_off_and_never_blocks_orders(tmp_path):
    app = make_app(tmp_path)
    try:
        with app.db.transaction() as tx:
            flags = {row["name"]: row["value"] for row in tx.execute("SELECT name, value FROM runtime_flag")}
            snapshot = app.health.latest_snapshot(tx)
        assert flags["backup_enforced"] == "0"
        assert app.report.accept_new_orders is True
        # 从未备份过：只告警（提示备份未强制执行），不阻塞
        assert "BACKUP_NOT_ENFORCED" in app.report.warnings
        assert any(a["code"] == "BACKUP_NOT_ENFORCED" for a in snapshot["alerts"])
    finally:
        app.close()


def test_startup_snapshot_records_last_verified_readable_at(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOICE_SECRET_BACKUP_OFFLINE_MEDIA", str(tmp_path / "media"))
    monkeypatch.setenv("INVOICE_SECRET_BACKUP_KEY", "s3-health-test-key")
    config_path, key_path = write_config(tmp_path)

    app = boot(config_path, key_file=key_path, allow_env_secrets=True, clock=clock())
    try:
        result = app.backup.run("daily_incremental")
    finally:
        app.close()

    app = boot(config_path, key_file=key_path, allow_env_secrets=True, clock=clock())
    try:
        with app.db.transaction() as tx:
            snapshot = app.health.latest_snapshot(tx)
            verified_at = app.health.last_verified_readable_at(tx)
        assert verified_at == result.verified_at
        assert snapshot["last_verified_readable_at"] == result.verified_at
        assert snapshot["backup_key_ok"] == 1
        assert app.report.accept_new_orders is True
    finally:
        app.close()


def test_restore_reconcile_entry_is_stub(tmp_path):
    app = make_app(tmp_path)
    try:
        with pytest.raises(AppError) as excinfo:
            reconcile_after_restore(db=app.db, health=app.health, clock=app.clock, task_ids=["t-1"])
        assert excinfo.value.code == "RESTORE_RECONCILE_NOT_IMPLEMENTED"
        assert excinfo.value.detail["task_ids"] == ["t-1"]
    finally:
        app.close()


def test_settings_project_archive_and_backup_fields(tmp_path):
    app = make_app(tmp_path)
    try:
        settings = app.settings
        assert settings.archive_layout == "by_year"
        assert settings.archive_store_ofd is True and settings.archive_store_xml is True
        assert settings.backup_enabled is True
        assert settings.backup_target_ref == "backup.offline_media"
        assert settings.backup_key_ref == "backup.key"
        assert settings.backup_verify_after_write is True
        assert settings.backup_retention_full_weeks == 8
        assert settings.backup_daily_incremental_at == "02:00"
        assert settings.backup_weekly_full_at == "SUN 03:00"
    finally:
        app.close()
