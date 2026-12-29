"""发票文件回传（A 通道：被动回复带 PDF）。

一条任务的 PDF 发到企微群/单聊，分三段：

1. **缓存**：按 ``task_id + pdf_sha256`` 查 ``media_cache``，命中就直接复用 ``media_id``；
2. **上传**：未命中时走 ``MediaUploader`` 的 init → chunk × N → finish；
3. **回复**：``AibotReplySink.send_file`` 用回调帧的 ``req_id`` 发 ``msgtype=file``。

失败口径（不硬猜、不吞事实）：

- 上传/发送失败都**只影响这次投递**，绝不改 ``invoice_task`` 状态——票已开成是既成事实；
- 失败按错误来源分两类：网络/超时/频率限制 → ``retryable=True``，
  参数/权限/文件格式错误 → ``retryable=False``；两类都进 ``pending_notify``，
  但错误码与可重试标记会写进审计，看板"重发 PDF"入口可人工重排；
- ``pending_notify`` 同一 ``(task_id, chat_id, user_id)`` 只保留一条，重复失败累加 ``attempts``。

刻意没做：主动发送（``aibot_send_msg``，B 通道）与定时重发 worker。
本模块只负责"这一次被动回复"，重发时机仍由业务进程/看板动作决定。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol

from app.clock import Clock, iso, plus
from app.errors import AppError
from app.gateway.wecom_media import (
    CHUNK_SIZE,
    MAX_CHUNKS,
    MEDIA_TTL_SECONDS,
    AibotUploadFrames,
    MediaUploadError,
    MediaUploader,
    UploadOptions,
    as_media_error,
)
from app.storage.db import Database
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_media import MediaCacheRepo
from app.storage.repo_notify import PendingNotifyRepo
from app.storage.repo_task import TaskRepo

PENDING_TTL_HOURS = 24
MAX_ERROR_TEXT = 500


class FileReplySink(Protocol):
    """文件被动回复出口（``AibotReplySink.send_file`` 满足本协议）。"""

    async def send_file(self, frame: Mapping[str, Any], media_id: str) -> Any: ...


@dataclass(frozen=True)
class DeliveryResult:
    task_id: str
    status: str                    # delivered / queued
    cache_hit: bool = False
    media_id: str | None = None
    upload_id: str | None = None
    retryable: bool | None = None
    error_code: str | None = None
    error_message: str | None = None
    pending_id: int | None = None


class FileDeliveryService:
    """把已归档的 PDF 通过被动回复发出去；失败入 ``pending_notify``。"""

    def __init__(
        self,
        *,
        db: Database,
        tasks: TaskRepo,
        cache: MediaCacheRepo,
        notify: PendingNotifyRepo,
        ledger: LedgerRepo,
        clock: Clock,
        sink: FileReplySink,
        archive_root: str | Path,
        uploader: MediaUploader | None = None,
        uploader_options: UploadOptions | None = None,
        ttl_seconds: int = MEDIA_TTL_SECONDS,
        pending_ttl_hours: int = PENDING_TTL_HOURS,
        logger: logging.Logger | Any | None = None,
    ) -> None:
        self.db = db
        self.tasks = tasks
        self.cache = cache
        self.notify = notify
        self.ledger = ledger
        self.clock = clock
        self.sink = sink
        self.archive_root = Path(archive_root)
        self.uploader = uploader
        self.uploader_options = uploader_options or UploadOptions()
        self.ttl_seconds = int(ttl_seconds)
        self.pending_ttl_hours = int(pending_ttl_hours)
        self.log = logger or logging.getLogger("app.gateway.wecom.delivery")

    # --- 装配 ---------------------------------------------------------------

    def attach_client(self, client: Any) -> None:
        """长连接建立后绑定上传通道（未显式注入 uploader 时生效）。"""
        if self.uploader is None:
            self.uploader = MediaUploader(
                AibotUploadFrames(client),
                options=self.uploader_options,
                logger=self.log,
            )

    def _require_uploader(self) -> MediaUploader:
        if self.uploader is None:
            raise RuntimeError("文件投递未绑定长连接客户端（uploader 为空）")
        return self.uploader

    def _now(self) -> str:
        return iso(self.clock.now())

    # --- 主入口 -------------------------------------------------------------

    async def deliver_task(
        self, frame: Mapping[str, Any], task_id: str, *, file_name: str | None = None
    ) -> DeliveryResult:
        """把 ``task_id`` 已归档的 PDF 被动回复出去。

        前置条件（不满足直接抛 ``AppError``，这属于调用方错误，不是投递失败）：
        任务必须是 ``SUCCEEDED`` 且 ``archive_state=ARCHIVED``，且 ``pdf_path`` 存在。
        """
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
            envelope = self.tasks.envelope_of(tx, task_id)

        if task["state"] != "SUCCEEDED":
            raise AppError(
                "MEDIA_DELIVER_NOT_ALLOWED",
                f"任务 {task_id} 当前状态 {task['state']}，只有 SUCCEEDED 才能回传发票文件",
                doc_ref="S10",
            )
        rel_path = str(task.get("pdf_path") or "")
        if task.get("archive_state") != "ARCHIVED" or not rel_path:
            raise AppError(
                "MEDIA_DELIVER_NO_PDF",
                "任务还没有已归档的 PDF（archive_state 不是 ARCHIVED）",
                doc_ref="S10",
            )

        target = self._resolve(rel_path)
        try:
            size = target.stat().st_size
        except OSError as exc:
            raise AppError(
                "MEDIA_DELIVER_NO_PDF",
                f"归档 PDF 不可读：{rel_path}（{type(exc).__name__}）",
                doc_ref="S10",
            ) from exc

        max_bytes = self.uploader_options.max_chunks * self.uploader_options.chunk_size
        if size <= 0:
            return self._queue(
                task_id=task_id,
                envelope=envelope,
                payload_ref=rel_path,
                error=MediaUploadError(
                    "MEDIA_FILE_EMPTY", f"归档 PDF 为空：{rel_path}", retryable=False, stage="prepare"
                ),
                trace_id=task.get("trace_id"),
                event_id=task.get("event_id"),
            )
        if size > max_bytes:
            return self._queue(
                task_id=task_id,
                envelope=envelope,
                payload_ref=rel_path,
                error=MediaUploadError(
                    "MEDIA_FILE_TOO_LARGE",
                    f"PDF {size} 字节超过 {MAX_CHUNKS} 片 × {CHUNK_SIZE // 1024}KB 的本地上限"
                    "（U3 未确认，见 docs/S10-发票文件回传.md）",
                    retryable=False,
                    stage="prepare",
                    detail={"size": size, "max_bytes": max_bytes},
                ),
                trace_id=task.get("trace_id"),
                event_id=task.get("event_id"),
            )

        try:
            data = target.read_bytes()
        except OSError as exc:
            raise AppError(
                "MEDIA_DELIVER_NO_PDF",
                f"归档 PDF 读取失败：{rel_path}（{type(exc).__name__}）",
                doc_ref="S10",
            ) from exc

        return await self.deliver_bytes(
            frame,
            task_id=task_id,
            data=data,
            file_name=file_name or target.name,
            chat_id=str(envelope.get("chat_id") or ""),
            user_id=str(envelope.get("initiator_user_id") or ""),
            payload_ref=rel_path,
            trace_id=task.get("trace_id"),
            event_id=task.get("event_id"),
            corpid=str(envelope.get("corpid") or ""),
            expected_sha256=task.get("pdf_sha256"),
        )

    async def deliver_bytes(
        self,
        frame: Mapping[str, Any],
        *,
        task_id: str,
        data: bytes,
        file_name: str,
        chat_id: str = "",
        user_id: str = "",
        payload_ref: str = "",
        trace_id: str | None = None,
        event_id: str | None = None,
        corpid: str | None = None,
        expected_sha256: str | None = None,
    ) -> DeliveryResult:
        """核心投递：缓存 → 上传 → 回复；所有投递失败都转 ``queued``。"""
        digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 and str(expected_sha256).lower() != digest:
            # 存档登记哈希与文件内容不一致：宁可发不出去，也不把错票发给客户。
            return self._queue(
                task_id=task_id,
                envelope={"chat_id": chat_id, "initiator_user_id": user_id, "corpid": corpid},
                payload_ref=payload_ref,
                error=MediaUploadError(
                    "MEDIA_FILE_HASH_MISMATCH",
                    "归档文件 SHA-256 与任务登记不一致，拒绝投递",
                    retryable=False,
                    stage="prepare",
                    detail={"expected": expected_sha256, "actual": digest},
                ),
                trace_id=trace_id,
                event_id=event_id,
            )

        cache_hit = False
        with self.db.transaction() as tx:
            cached = self.cache.get(tx, task_id=task_id, pdf_sha256=digest, now=self._now())
        if cached is not None and str(cached.get("media_id") or ""):
            cache_hit = True
            media_id = str(cached["media_id"])
            upload_id = None if cached.get("upload_id") is None else str(cached.get("upload_id"))
            total_chunks = None
            with self.db.transaction() as tx:
                self.cache.touch(tx, task_id=task_id, pdf_sha256=digest, now=self._now())
        else:
            try:
                media = await self._require_uploader().upload(data, file_name)
            except MediaUploadError as exc:
                return self._queue(
                    task_id=task_id,
                    envelope={"chat_id": chat_id, "initiator_user_id": user_id, "corpid": corpid},
                    payload_ref=payload_ref,
                    error=exc,
                    trace_id=trace_id,
                    event_id=event_id,
                )
            except Exception as exc:  # noqa: BLE001 - 未预期异常同样不能影响开票结果
                return self._queue(
                    task_id=task_id,
                    envelope={"chat_id": chat_id, "initiator_user_id": user_id, "corpid": corpid},
                    payload_ref=payload_ref,
                    error=as_media_error(exc, stage="upload"),
                    trace_id=trace_id,
                    event_id=event_id,
                )
            media_id = media.media_id
            upload_id = media.upload_id
            total_chunks = media.total_chunks
            with self.db.transaction() as tx:
                self.cache.upsert(
                    tx,
                    task_id=task_id,
                    pdf_sha256=digest,
                    media_id=media.media_id,
                    upload_id=media.upload_id,
                    file_name=file_name,
                    file_size=len(data),
                    media_type=media.media_type,
                    created_at=self._now(),
                    expires_at=iso(plus(self.clock.now(), seconds=self.ttl_seconds)),
                    now=self._now(),
                )

        try:
            await self.sink.send_file(frame, media_id)
        except Exception as exc:  # noqa: BLE001 - 发送失败入队，不抛给开票链路
            return self._queue(
                task_id=task_id,
                envelope={"chat_id": chat_id, "initiator_user_id": user_id, "corpid": corpid},
                payload_ref=payload_ref,
                error=as_media_error(exc, stage="reply"),
                trace_id=trace_id,
                event_id=event_id,
            )

        now = self._now()
        with self.db.transaction() as tx:
            self.ledger.audit(
                tx,
                at=now,
                actor="system",
                action="media.deliver",
                outcome="ok",
                trace_id=trace_id,
                task_id=task_id,
                event_id=event_id,
                corpid=corpid,
                chat_id=chat_id,
                user_id=user_id,
                lane="system",
                object_type="invoice_task",
                object_id=task_id,
                detail={
                    "cache_hit": cache_hit,
                    "bytes": len(data),
                    "total_chunks": total_chunks,
                    "media_id_prefix": media_id[:6] + "***",
                },
            )
        self.log.info(
            "发票文件已回传：task=%s cache_hit=%s bytes=%s",
            task_id,
            cache_hit,
            len(data),
        )
        return DeliveryResult(
            task_id=task_id,
            status="delivered",
            cache_hit=cache_hit,
            media_id=media_id,
            upload_id=upload_id,
        )

    # --- 内部 ---------------------------------------------------------------

    def _resolve(self, rel_path: str) -> Path:
        root = self.archive_root.resolve()
        target = (root / rel_path).resolve()
        if target != root and root not in target.parents:
            raise AppError("MEDIA_DELIVER_NO_PDF", "归档路径越出存档根目录", doc_ref="S10")
        return target

    def _queue(
        self,
        *,
        task_id: str,
        envelope: Mapping[str, Any],
        payload_ref: str,
        error: MediaUploadError,
        trace_id: str | None,
        event_id: str | None,
    ) -> DeliveryResult:
        """投递失败：进 ``pending_notify`` + 审计；不碰任务状态。"""
        now = self._now()
        expire_at = iso(plus(self.clock.now(), hours=self.pending_ttl_hours))
        message = f"{error.code}: {error.message}"[:MAX_ERROR_TEXT]
        chat_id = str(envelope.get("chat_id") or "")
        user_id = str(envelope.get("initiator_user_id") or "")
        corpid = None if envelope.get("corpid") is None else str(envelope.get("corpid"))
        with self.db.transaction() as tx:
            pending_id = self.notify.enqueue(
                tx,
                task_id=task_id,
                chat_id=chat_id,
                user_id=user_id,
                payload_ref=payload_ref,
                now=now,
                expire_at=expire_at,
                last_error=message,
            )
            self.ledger.audit(
                tx,
                at=now,
                actor="system",
                action="media.deliver",
                outcome="error",
                trace_id=trace_id,
                task_id=task_id,
                event_id=event_id,
                corpid=corpid,
                chat_id=chat_id,
                user_id=user_id,
                lane="system",
                object_type="pending_notify",
                object_id=str(pending_id),
                error_code=error.code,
                detail={
                    "stage": error.stage,
                    "retryable": error.retryable,
                    "errcode": error.errcode,
                    "pending_id": pending_id,
                    **dict(error.detail),
                },
            )
        logger = self.log.error if not error.retryable else self.log.warning
        logger(
            "发票文件回传失败并已入待重发队列：task=%s stage=%s code=%s retryable=%s pending_id=%s",
            task_id,
            error.stage,
            error.code,
            error.retryable,
            pending_id,
        )
        return DeliveryResult(
            task_id=task_id,
            status="queued",
            cache_hit=False,
            media_id=None,
            retryable=error.retryable,
            error_code=error.code,
            error_message=error.message,
            pending_id=pending_id,
        )
