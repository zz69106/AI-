"""S3 备份：增量/全量、AES-256-GCM、写后回读哈希校验、密钥只走 ref。

备份内容用合成 PDF + 测试库，不含任何真实发票数据。
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import pytest

from app.backup.cipher import key_from_secret, unseal
from app.errors import AppError
from app.storage.fsutil import read_back as real_read_back
from tests.skeleton_support import frame, make_app, seed_org
from tests.test_s3_archive import succeeded_task, synthetic_pdf

TEST_KEY = "s3-test-backup-key-do-not-use-in-prod"
TARGET_REF = "backup.offline_media"
KEY_REF = "backup.key"


def backup_app(tmp_path, monkeypatch, *, with_key: bool = True):
    monkeypatch.setenv("INVOICE_SECRET_BACKUP_OFFLINE_MEDIA", str(tmp_path / "media"))
    if with_key:
        monkeypatch.setenv("INVOICE_SECRET_BACKUP_KEY", TEST_KEY)
    return make_app(tmp_path, allow_env_secrets=True)


def read_manifest(app, result) -> dict:
    blob = (app.backup.target_root() / result.artifact_rel_path).read_bytes()
    plain = unseal(key_from_secret(TEST_KEY), blob)
    with zipfile.ZipFile(io.BytesIO(plain)) as archive:
        return json.loads(archive.read("manifest.json"))


def test_daily_backup_encrypts_verifies_and_records_health(tmp_path, monkeypatch):
    app = backup_app(tmp_path, monkeypatch)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)
        app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("backup")}, by="ops")

        result = app.backup.run("daily_incremental")

        artifact = app.backup.target_root() / result.artifact_rel_path
        blob = artifact.read_bytes()
        assert result.status == "ok" and result.verify_ok is True
        assert artifact.exists()
        assert hashlib.sha256(blob).hexdigest() == result.sha256
        assert len(blob) == result.bytes
        assert blob.startswith(b"INVBK1\n")
        assert TEST_KEY.encode("utf-8") not in blob          # 密钥不落明文
        assert b"SQLite format 3" not in blob                # 运行库是加密的
        assert result.included_files == 1

        manifest = read_manifest(app, result)
        assert manifest["database"]["path"] == "runtime.db"
        assert [item["path"] for item in manifest["files"]] == [f"2026/{task['task_id']}.pdf"]

        with app.db.transaction() as tx:
            run = app.backup_repo.get(tx, result.run_id)
            snapshot = app.health.latest_snapshot(tx)
            verified_at = app.health.last_verified_readable_at(tx)
        assert run["status"] == "ok" and run["verify_ok"] == 1 and run["encrypted"] == 1
        assert run["target_ref"] == TARGET_REF                  # 只存 ref，不存绝对路径
        assert run["artifact_rel_path"] == result.artifact_rel_path
        assert run["artifact_sha256"] == result.sha256
        assert verified_at == result.verified_at
        assert snapshot["last_verified_readable_at"] == result.verified_at
        assert snapshot["backup_key_ok"] == 1
    finally:
        app.close()


def test_readback_hash_mismatch_fails_backup_without_closing_gate(tmp_path, monkeypatch):
    app = backup_app(tmp_path, monkeypatch)
    try:
        def corrupted(path):
            data = bytearray(real_read_back(path))
            data[-1] ^= 0xFF
            return bytes(data)

        monkeypatch.setattr("app.backup.service.read_back", corrupted)

        with pytest.raises(AppError) as excinfo:
            app.backup.run("daily_incremental")
        assert excinfo.value.code == "BACKUP_VERIFY_FAILED"

        with app.db.transaction() as tx:
            latest = app.backup_repo.recent(tx, limit=1)[0]
            verified_at = app.health.last_verified_readable_at(tx)
            snapshot = app.health.latest_snapshot(tx)
            flags = {row["name"]: row["value"] for row in tx.execute("SELECT name, value FROM runtime_flag")}
        assert latest["status"] == "failed"
        assert latest["verify_ok"] == 0
        assert latest["error_code"] == "BACKUP_VERIFY_FAILED"
        assert verified_at is None
        assert snapshot["last_verified_readable_at"] is None

        # backup_enforced 保持关闭：备份失败不关接单闸门
        assert flags["backup_enforced"] == "0"
        assert flags["accept_new_orders"] == "1"
        second = app.gateway.ingest(frame("再看一下这个月的发票", msgid="msg-after-backup-fail"))
        assert second.accepted is True
    finally:
        app.close()


def test_incremental_only_packs_changed_archives_and_full_packs_all(tmp_path, monkeypatch):
    app = backup_app(tmp_path, monkeypatch)
    try:
        org_id = seed_org(app)
        first = succeeded_task(app, org_id, msgid="msg-inc-1", invoice_no="SYNTH-1001")
        app.pipeline.archive_artifacts(first["task_id"], {"pdf": synthetic_pdf("first")}, by="ops")
        daily_one = app.backup.run("daily_incremental")
        assert daily_one.included_files == 1

        app.clock.advance(minutes=6)
        other_org = seed_org(app, "org-2")
        second = succeeded_task(app, other_org, msgid="msg-inc-2", invoice_no="SYNTH-1002")
        app.pipeline.archive_artifacts(second["task_id"], {"pdf": synthetic_pdf("second")}, by="ops")

        daily_two = app.backup.run("daily_incremental")
        assert daily_two.included_files == 1
        manifest_two = read_manifest(app, daily_two)
        assert [item["path"] for item in manifest_two["files"]] == [f"2026/{second['task_id']}.pdf"]
        assert manifest_two["base_run_id"] == daily_one.run_id
        assert manifest_two["archive_total"] == 2

        full = app.backup.run("weekly_full")
        manifest_full = read_manifest(app, full)
        assert full.included_files == 2
        assert manifest_full["base_run_id"] is None
        assert {item["path"] for item in manifest_full["files"]} == {
            f"2026/{first['task_id']}.pdf",
            f"2026/{second['task_id']}.pdf",
        }
    finally:
        app.close()


def test_missing_key_ref_fails_fast_without_writing_artifact(tmp_path, monkeypatch):
    app = backup_app(tmp_path, monkeypatch, with_key=False)
    try:
        with pytest.raises(AppError) as excinfo:
            app.backup.run("daily_incremental")
        assert excinfo.value.code == "CFG-5001"

        with app.db.transaction() as tx:
            latest = app.backup_repo.recent(tx, limit=1)[0]
        assert latest["status"] == "failed"
        assert latest["error_code"] == "CFG-5001"
        media = tmp_path / "media"
        assert not media.exists() or not any(media.rglob("*.enc"))
    finally:
        app.close()


def test_key_material_never_stored_in_database(tmp_path, monkeypatch):
    app = backup_app(tmp_path, monkeypatch)
    try:
        app.backup.run("daily_incremental")
        with app.db.transaction() as tx:
            runs = [dict(row) for row in tx.execute("SELECT * FROM backup_run")]
        haystack = repr(runs)
        assert TEST_KEY not in haystack
        assert str(tmp_path) not in haystack        # backup_run 只存 ref 与相对路径
        for run in runs:
            assert not str(run["artifact_rel_path"] or "").startswith(("/", "\\"))
    finally:
        app.close()


def test_unknown_backup_kind_is_rejected(tmp_path, monkeypatch):
    app = backup_app(tmp_path, monkeypatch)
    try:
        with pytest.raises(AppError) as excinfo:
            app.backup.run("hourly")
        assert excinfo.value.code == "BACKUP_KIND_UNSUPPORTED"
    finally:
        app.close()
