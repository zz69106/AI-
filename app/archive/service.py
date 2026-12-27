"""存档落盘（S3 / §4.2.5）。

范围与口径：

- 只处理**已成功**（``SUCCEEDED``）的任务；未成功一律拒绝，避免"先存档再补状态"；
- 路径按年布局、文件名用 ``task_id`` 派生（``app/archive/paths.py``），不自增、不排序；
- 落盘顺序：写临时文件 → ``os.replace`` 原子替换 → 回读校验 SHA-256；
- ``archive_state`` 单向流转：``PENDING → ARCHIVED / ARCHIVE_FAILED / CONFLICT``，
  已是终态时再次落盘只升级为 ``CONFLICT``，**绝不覆写已有产物、绝不回退到 PENDING**；
- 冲突与失败都要留痕：``audit_event`` + ``archive_object``，失败时清理本次写了一半的文件。

刻意没做：归档压缩、跨年迁移、恢复后对账（``app/ops/restore.py`` 只留入口）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from app.archive import paths as archive_paths
from app.archive.state import ARCHIVED, ARCHIVE_FAILED, CONFLICT, PENDING, ensure_transition
from app.clock import Clock, iso
from app.errors import AppError
from app.storage.db import Database
from app.storage.fsutil import read_back, sha256_bytes, write_atomic
from app.storage.repo_archive import ArchiveRepo
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_task import TaskRepo

ARCHIVE_KINDS = ("pdf", "ofd", "xml")

WRITE_FAILED_RULE = "ARCHIVE_WRITE_FAILED"
CONFLICT_RULE = "ARCHIVE_CONFLICT"
PDF_REQUIRED_RULE = "ARCHIVE_PDF_REQUIRED"
NOT_ALLOWED_RULE = "ARCHIVE_NOT_ALLOWED"


class ArchiveWriteError(Exception):
    """写入或回读校验失败（与 ``OSError`` 分开，便于区分磁盘错误与内容错误）。"""



@dataclass(frozen=True)
class ArchiveResult:
    task_id: str
    archive_state: str
    objects: tuple[Mapping[str, Any], ...]
    root: Path


class ArchiveService:
    def __init__(
        self,
        *,
        db: Database,
        tasks: TaskRepo,
        archive_repo: ArchiveRepo,
        ledger: LedgerRepo,
        clock: Clock,
        settings: Any,
        root: Path | None = None,
    ) -> None:
        self.db = db
        self.tasks = tasks
        self.repo = archive_repo
        self.ledger = ledger
        self.clock = clock
        self.settings = settings
        self.root = Path(root or settings.archive_path)

    def _now(self) -> str:
        return iso(self.clock.now())

    # --- 主入口 -------------------------------------------------------------

    def archive_task(
        self,
        task_id: str,
        artifacts: Mapping[str, bytes],
        *,
        by: str = "system",
    ) -> ArchiveResult:
        """把 PDF/OFD/XML 落到 ``<archive>/<年>/<task_id>.<ext>``。

        返回结果或抛 ``AppError``；无论哪条路径，库里的 ``archive_state`` 与
        ``archive_object`` 都只前进一步（不会出现"文件写了但状态没落"）。
        """
        now = self._now()
        selected = self._select(artifacts)

        conflict_reason: str | None = None
        failure: AppError | None = None

        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
            if task["state"] != "SUCCEEDED":
                raise AppError(
                    NOT_ALLOWED_RULE,
                    f"任务 {task_id} 当前状态 {task['state']}，只有 SUCCEEDED 才能存档",
                    doc_ref="§4.2.5",
                )

            year = archive_paths.archive_year(task, fallback_year=self.clock.now().year)
            targets = {
                kind: archive_paths.rel_path(task_id, kind, year) for kind in selected
            }

            current = task.get("archive_state") or PENDING
            if current != PENDING:
                conflict_reason = f"archive_state={current}"
                self._mark_conflict(tx, task, now=now, by=by, reason=conflict_reason, targets=targets)
            else:
                existing = [rel for rel in targets.values() if archive_paths.absolute(self.root, rel).exists()]
                if existing:
                    conflict_reason = "target_exists:" + ",".join(sorted(existing))
                    self._mark_conflict(tx, task, now=now, by=by, reason=conflict_reason, targets=targets)
                else:
                    try:
                        self._write_all(targets, selected)
                    except (OSError, ArchiveWriteError) as exc:
                        failure = AppError(
                            WRITE_FAILED_RULE,
                            f"存档写入失败：{type(exc).__name__}"
                            + (f"（errno={exc.errno}）" if getattr(exc, "errno", None) else ""),
                            doc_ref="§4.2.5",
                            detail={"kinds": sorted(targets), "rel_paths": sorted(targets.values())},
                        )
                        self._mark_failed(tx, task, now=now, by=by, targets=targets, selected=selected, exc=exc)
                    else:
                        self._mark_archived(tx, task, now=now, by=by, targets=targets, selected=selected)

            result = ArchiveResult(
                task_id=task_id,
                archive_state=self.tasks.load(tx, task_id)["archive_state"],
                objects=tuple(self.repo.objects(tx, task_id)),
                root=self.root,
            )

        if conflict_reason is not None:
            raise AppError(
                CONFLICT_RULE,
                f"任务 {task_id} 存档冲突：{conflict_reason}；已有产物不覆盖，需人工处置",
                doc_ref="§4.2.5",
                detail={"task_id": task_id, "reason": conflict_reason},
            )
        if failure is not None:
            raise failure
        return result

    # --- 步骤 ---------------------------------------------------------------

    def _select(self, artifacts: Mapping[str, bytes]) -> dict[str, tuple[bytes, str]]:
        unknown = sorted(set(artifacts) - set(ARCHIVE_KINDS))
        if unknown:
            raise AppError(
                "ARCHIVE_KIND_UNSUPPORTED",
                f"不支持的存档类型：{','.join(unknown)}（只接受 pdf/ofd/xml）",
                doc_ref="§4.2.5",
            )
        allowed = {"pdf"}
        if bool(self.settings.archive_store_ofd):
            allowed.add("ofd")
        if bool(self.settings.archive_store_xml):
            allowed.add("xml")

        selected: dict[str, tuple[bytes, str]] = {}
        for kind, raw in artifacts.items():
            if kind not in allowed or raw is None:
                continue
            data = bytes(raw)
            if not data:
                raise AppError("ARCHIVE_EMPTY_ARTIFACT", f"{kind} 内容为空，拒绝落盘", doc_ref="§4.2.5")
            selected[kind] = (data, sha256_bytes(data))
        if "pdf" not in selected:
            raise AppError(PDF_REQUIRED_RULE, "存档至少要有 PDF 产物", doc_ref="§4.2.5")
        return selected

    def _write_all(self, targets: Mapping[str, str], selected: Mapping[str, tuple[bytes, str]]) -> None:
        placed: list[Path] = []
        try:
            for kind, rel in targets.items():
                data, digest = selected[kind]
                target = archive_paths.absolute(self.root, rel)
                write_atomic(target, data)
                placed.append(target)
                if sha256_bytes(read_back(target)) != digest:
                    raise ArchiveWriteError(f"回读哈希不一致：{rel}")
        except BaseException:
            for path in placed:
                path.unlink(missing_ok=True)
            raise

    def _mark_archived(
        self,
        tx,
        task: Mapping[str, Any],
        *,
        now: str,
        by: str,
        targets: Mapping[str, str],
        selected: Mapping[str, tuple[bytes, str]],
    ) -> None:
        ensure_transition(task.get("archive_state") or PENDING, ARCHIVED)
        updated = {
            **task,
            "archive_state": ARCHIVED,
            "pdf_path": targets["pdf"],
            "pdf_sha256": selected["pdf"][1],
            "updated_at": now,
        }
        if "ofd" in targets:
            updated["ofd_path"] = targets["ofd"]
        if "xml" in targets:
            updated["xml_path"] = targets["xml"]

        self.tasks.update(tx, updated)
        for kind, rel in sorted(targets.items()):
            data, digest = selected[kind]
            self.repo.insert_object(
                tx,
                task_id=str(task["task_id"]),
                kind=kind,
                rel_path=rel,
                archive_state=ARCHIVED,
                sha256=digest,
                bytes=len(data),
                written_at=now,
                verified_at=now,
            )
        self.ledger.audit(
            tx,
            at=now,
            actor=by,
            action="archive.write",
            outcome="ok",
            trace_id=task.get("trace_id"),
            task_id=task["task_id"],
            event_id=task.get("event_id"),
            corpid=task.get("corpid"),
            chat_id=task.get("chat_id"),
            user_id=task.get("initiator_user_id"),
            lane="transaction",
            object_type="invoice_task",
            object_id=task["task_id"],
            detail={
                "objects": [
                    {"kind": kind, "rel_path": rel, "sha256": selected[kind][1], "bytes": len(selected[kind][0])}
                    for kind, rel in sorted(targets.items())
                ]
            },
        )

    def _mark_failed(
        self,
        tx,
        task: Mapping[str, Any],
        *,
        now: str,
        by: str,
        targets: Mapping[str, str],
        selected: Mapping[str, tuple[bytes, str]],
        exc: BaseException,
    ) -> None:
        ensure_transition(task.get("archive_state") or PENDING, ARCHIVE_FAILED)
        updated = {**task, "archive_state": ARCHIVE_FAILED, "updated_at": now}
        self.tasks.update(tx, updated)
        for kind, rel in sorted(targets.items()):
            self.repo.insert_object(
                tx,
                task_id=str(task["task_id"]),
                kind=kind,
                rel_path=rel,
                archive_state=ARCHIVE_FAILED,
                sha256=selected[kind][1],
                bytes=len(selected[kind][0]),
                written_at=None,
                verified_at=None,
            )
        self.ledger.audit(
            tx,
            at=now,
            actor=by,
            action="archive.write",
            outcome="error",
            trace_id=task.get("trace_id"),
            task_id=task["task_id"],
            event_id=task.get("event_id"),
            corpid=task.get("corpid"),
            chat_id=task.get("chat_id"),
            user_id=task.get("initiator_user_id"),
            lane="transaction",
            object_type="invoice_task",
            object_id=task["task_id"],
            error_code=WRITE_FAILED_RULE,
            detail={
                "kinds": sorted(targets),
                "rel_paths": sorted(targets.values()),
                "exc": type(exc).__name__,
                "errno": getattr(exc, "errno", None),
            },
        )

    def _mark_conflict(
        self,
        tx,
        task: Mapping[str, Any],
        *,
        now: str,
        by: str,
        reason: str,
        targets: Mapping[str, str],
    ) -> None:
        ensure_transition(task.get("archive_state") or PENDING, CONFLICT)
        updated = {**task, "archive_state": CONFLICT, "updated_at": now}
        self.tasks.update(tx, updated)
        self.ledger.audit(
            tx,
            at=now,
            actor=by,
            action="archive.conflict",
            outcome="denied",
            trace_id=task.get("trace_id"),
            task_id=task["task_id"],
            event_id=task.get("event_id"),
            corpid=task.get("corpid"),
            chat_id=task.get("chat_id"),
            user_id=task.get("initiator_user_id"),
            lane="transaction",
            object_type="invoice_task",
            object_id=task["task_id"],
            error_code=CONFLICT_RULE,
            detail={"reason": reason, "rel_paths": sorted(targets.values())},
        )
