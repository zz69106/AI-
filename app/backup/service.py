"""备份（S3 / §4.2.3）：每日增量 + 每周全量，写后回读校验。

一次备份的运行顺序：

```
建 backup_run(running)
  → 解析备份密钥（*_ref → SecretProvider，不落明文）
  → 解析备份介质（target_ref → 目录；配置里不存绝对路径）
  → 打包：manifest.json + runtime.db（SQLite 在线快照）+ 存档文件
  → AES-256-GCM 加密落盘（同目录临时文件 + os.replace）
  → 写后回读：SHA-256 比对 + 解密（GCM tag）+ 逐文件哈希比对
  → backup_run(ok, verify_ok=1) + 健康快照 last_verified_readable_at
```

**增量口径**：每日增量只打包「相对上一次成功备份发生变化」的存档文件；
运行库每次都打完整在线快照（一机构一库，体积可控），不做页级增量。
每周全量打包全部存档文件。基准清单从上一次成功备份的加密产物里读，
读不出来就退化成全量（宁可多备，不可少备）。

``storage.backup.verify_after_write`` 目前恒为 true；本服务**无条件**做写后回读校验，
避免配置被改错时把"没校验过的备份"当成可用备份。

硬约束：
- ``backup_enforced`` 开关不在这里改：备份失败只落 ``backup_run`` 与审计，
  不关闭接单开关（S3 明确不强制阻断开票）；
- 密钥、明文税号、金额都不进日志/异常文本；``backup_run`` 只存 ``*_ref`` 与相对路径。
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from app.backup.cipher import BackupCryptoError, key_from_secret, seal, unseal
from app.clock import Clock, iso
from app.errors import AppError
from app.storage.db import Database
from app.storage.fsutil import read_back, sha256_bytes, write_atomic
from app.storage.repo_backup import BackupRepo
from app.storage.repo_health import HealthRepo

DAILY = "daily_incremental"
WEEKLY_FULL = "weekly_full"
KINDS = (DAILY, WEEKLY_FULL)

MANIFEST_NAME = "manifest.json"
DATABASE_NAME = "runtime.db"
ARCHIVE_PREFIX = "archive/"

WRITE_FAILED_RULE = "BACKUP_WRITE_FAILED"
VERIFY_FAILED_RULE = "BACKUP_VERIFY_FAILED"
TARGET_RULE = "BACKUP_TARGET_UNRESOLVED"


@dataclass(frozen=True)
class BackupResult:
    run_id: int
    kind: str
    status: str
    verify_ok: bool
    artifact_rel_path: str
    artifact: Path
    sha256: str
    bytes: int
    included_files: int
    verified_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "kind": self.kind,
            "status": self.status,
            "verify_ok": self.verify_ok,
            "artifact_rel_path": self.artifact_rel_path,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "included_files": self.included_files,
            "last_verified_readable_at": self.verified_at,
        }


class BackupService:
    def __init__(
        self,
        *,
        db: Database,
        health: HealthRepo,
        repo: BackupRepo,
        settings: Any,
        clock: Clock,
        provider: Any | None,
        target_dir: str | Path | None = None,
    ) -> None:
        self.db = db
        self.health = health
        self.repo = repo
        self.settings = settings
        self.clock = clock
        self.provider = provider
        self._target_dir = None if target_dir is None else Path(target_dir)

    def _now(self) -> str:
        return iso(self.clock.now())

    def use_target_dir(self, path: str | Path) -> None:
        """本机验证时临时指定备份介质目录（生产走 ``storage.backup.target_ref``）。"""
        self._target_dir = Path(path)

    # --- 介质与密钥 ---------------------------------------------------------

    def target_root(self) -> Path:
        if self._target_dir is not None:
            root = self._target_dir
        else:
            ref = str(self.settings.backup_target_ref or "")
            if not ref:
                raise AppError(TARGET_RULE, "未配置 storage.backup.target_ref", doc_ref="§3.4")
            if self.provider is None:
                raise AppError(
                    "CFG-5001",
                    f"备份介质引用 {ref!r} 无法解析：没有可用的 *_ref 取值通道",
                    doc_ref="§3.4",
                )
            root = Path(self.provider.get(ref)).expanduser()
        return root.resolve()

    def _key(self) -> bytes:
        ref = str(self.settings.backup_key_ref or "")
        if not ref:
            raise AppError(TARGET_RULE, "未配置 storage.backup.key_ref", doc_ref="§3.4")
        if self.provider is None:
            raise AppError(
                "CFG-5001",
                f"备份密钥引用 {ref!r} 无法解析：没有可用的 *_ref 取值通道",
                doc_ref="§3.4",
            )
        return key_from_secret(self.provider.get(ref))

    # --- 主入口 -------------------------------------------------------------

    def run(self, kind: str = DAILY) -> BackupResult:
        if kind not in KINDS:
            raise AppError(
                "BACKUP_KIND_UNSUPPORTED",
                f"未知备份类型 {kind!r}（只接受 {'/'.join(KINDS)}）",
                doc_ref="§4.2.3",
            )
        now = self._now()
        with self.db.transaction() as tx:
            run_id = self.repo.start(
                tx, kind=kind, started_at=now, target_ref=str(self.settings.backup_target_ref or "")
            )

        try:
            key = self._key()
            root = self.target_root()
            payload, manifest = self._build_payload(kind, now)
            blob = seal(key, payload)
        except AppError as exc:
            self._finish_failed(run_id, exc.code)
            raise
        except (OSError, BackupCryptoError) as exc:
            self._finish_failed(run_id, WRITE_FAILED_RULE)
            raise AppError(
                WRITE_FAILED_RULE,
                f"备份打包/加密失败：{type(exc).__name__}",
                doc_ref="§4.2.3",
            ) from exc

        stamp = self.clock.now().strftime("%Y%m%dT%H%M%S")
        rel_path = f"{kind}/{self.clock.now().year}/backup-{kind}-{stamp}-r{run_id}.enc"
        artifact = root / rel_path

        try:
            artifact.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(artifact, blob)
        except OSError as exc:
            self._finish_failed(run_id, WRITE_FAILED_RULE)
            raise AppError(
                WRITE_FAILED_RULE,
                f"备份写入失败：{type(exc).__name__}（errno={exc.errno}）",
                doc_ref="§4.2.3",
            ) from exc

        digest = sha256_bytes(blob)
        try:
            self._verify(artifact, key, digest, manifest)
        except AppError as exc:
            self._finish_failed(
                run_id,
                exc.code,
                artifact_rel_path=rel_path,
                artifact_sha256=digest,
                artifact_bytes=len(blob),
            )
            raise
        except (BackupCryptoError, zipfile.BadZipFile, KeyError, ValueError, json.JSONDecodeError) as exc:
            self._finish_failed(
                run_id,
                VERIFY_FAILED_RULE,
                artifact_rel_path=rel_path,
                artifact_sha256=digest,
                artifact_bytes=len(blob),
            )
            raise AppError(
                VERIFY_FAILED_RULE,
                f"备份写后回读校验失败：{type(exc).__name__}",
                doc_ref="§4.2.3",
            ) from exc

        verified_at = self._now()
        with self.db.transaction() as tx:
            self.repo.finish(
                tx,
                run_id,
                finished_at=verified_at,
                status="ok",
                bytes=len(blob),
                encrypted=1,
                verify_ok=1,
                artifact_sha256=digest,
                artifact_rel_path=rel_path,
            )
            self.health.record_snapshot(
                tx,
                snapshot_at=verified_at,
                mode="normal",
                disk_free_pct=None,
                disk_free_bytes_by_volume=None,
                integrity_check_at=None,
                integrity_ok=None,
                last_backup_at=verified_at,
                backup_age_days=0,
                consecutive_backup_fail_days=0,
                last_verified_readable_at=verified_at,
                backup_key_ok=True,
            )

        return BackupResult(
            run_id=run_id,
            kind=kind,
            status="ok",
            verify_ok=True,
            artifact_rel_path=rel_path,
            artifact=artifact,
            sha256=digest,
            bytes=len(blob),
            included_files=len(manifest["files"]),
            verified_at=verified_at,
        )

    # --- 打包 ---------------------------------------------------------------

    def _build_payload(self, kind: str, now: str) -> tuple[bytes, dict[str, Any]]:
        files = self._archive_files()
        included = files
        base_run_id: int | None = None
        if kind == DAILY:
            base = self._previous_manifest()
            if base is not None:
                known = {
                    str(item.get("path")): str(item.get("sha256"))
                    for item in base.get("files", [])
                    if isinstance(item, Mapping)
                }
                included = [item for item in files if known.get(item["path"]) != item["sha256"]]
                base_run_id = int(base.get("run_id") or 0) or None

        database_bytes, database_sha = self._database_snapshot()
        manifest: dict[str, Any] = {
            "schema": "backup/1",
            "kind": kind,
            "created_at": now,
            "incremental": kind == DAILY,
            "base_run_id": base_run_id,
            "database": {
                "path": DATABASE_NAME,
                "sha256": database_sha,
                "bytes": len(database_bytes),
            },
            "files": [
                {"path": item["path"], "sha256": item["sha256"], "bytes": item["bytes"]}
                for item in included
            ],
            "archive_total": len(files),
        }

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, sort_keys=True))
            archive.writestr(DATABASE_NAME, database_bytes)
            for item in included:
                archive.write(item["abs"], arcname=ARCHIVE_PREFIX + item["path"])
        return buffer.getvalue(), manifest

    def _archive_files(self) -> list[dict[str, Any]]:
        root = Path(self.settings.archive_path)
        if not root.exists():
            return []
        items: list[dict[str, Any]] = []
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.name.startswith("."):
                continue
            data = path.read_bytes()
            items.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "abs": path,
                    "sha256": sha256_bytes(data),
                    "bytes": len(data),
                }
            )
        return items

    def _database_snapshot(self) -> tuple[bytes, str]:
        handle, name = tempfile.mkstemp(suffix=".db", prefix="invoice-backup-")
        os.close(handle)
        try:
            destination = sqlite3.connect(name)
            try:
                with destination:
                    self.db.conn.backup(destination)
            finally:
                destination.close()
            data = Path(name).read_bytes()
            return data, sha256_bytes(data)
        finally:
            Path(name).unlink(missing_ok=True)

    def _previous_manifest(self) -> dict[str, Any] | None:
        """读上一次成功备份的清单；读不出来就返回 None（本次退化为全量）。"""
        with self.db.transaction() as tx:
            latest = self.repo.latest_success(tx)
        if latest is None or not latest.get("artifact_rel_path"):
            return None
        try:
            root = self.target_root()
            key = self._key()
            blob = read_back(root / str(latest["artifact_rel_path"]))
            with zipfile.ZipFile(io.BytesIO(unseal(key, blob))) as archive:
                manifest = json.loads(archive.read(MANIFEST_NAME))
            if not isinstance(manifest, dict):
                return None
            manifest["run_id"] = latest["id"]
            return manifest
        except Exception:
            return None

    # --- 写后回读校验 -------------------------------------------------------

    def _verify(self, artifact: Path, key: bytes, expected_sha: str, manifest: Mapping[str, Any]) -> None:
        blob = read_back(artifact)
        actual = sha256_bytes(blob)
        if actual != expected_sha:
            raise AppError(
                VERIFY_FAILED_RULE,
                f"备份写后回读哈希不一致：期望 {expected_sha[:12]}…，实际 {actual[:12]}…",
                doc_ref="§4.2.3",
            )
        plain = unseal(key, blob)
        with zipfile.ZipFile(io.BytesIO(plain)) as archive:
            stored = json.loads(archive.read(MANIFEST_NAME))
            if stored != manifest:
                raise AppError(VERIFY_FAILED_RULE, "备份清单与内存清单不一致", doc_ref="§4.2.3")
            database = archive.read(DATABASE_NAME)
            if sha256_bytes(database) != manifest["database"]["sha256"]:
                raise AppError(VERIFY_FAILED_RULE, "备份内运行库哈希不一致", doc_ref="§4.2.3")
            for item in manifest["files"]:
                if sha256_bytes(archive.read(ARCHIVE_PREFIX + item["path"])) != item["sha256"]:
                    raise AppError(
                        VERIFY_FAILED_RULE,
                        f"备份内文件哈希不一致：{item['path']}",
                        doc_ref="§4.2.3",
                    )

    def _finish_failed(
        self,
        run_id: int,
        code: str,
        *,
        artifact_rel_path: str | None = None,
        artifact_sha256: str | None = None,
        artifact_bytes: int | None = None,
    ) -> None:
        """失败也要留痕：产物路径与哈希（若有）一并记录，便于定位与清理。"""
        with self.db.transaction() as tx:
            self.repo.finish(
                tx,
                run_id,
                finished_at=self._now(),
                status="failed",
                bytes=artifact_bytes,
                encrypted=1 if artifact_rel_path else None,
                verify_ok=0,
                error_code=code,
                artifact_sha256=artifact_sha256,
                artifact_rel_path=artifact_rel_path,
            )
