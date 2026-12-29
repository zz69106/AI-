"""企微智能机器人长连接入口（S1 真入口）。

职责边界：

- 用 ``wecom-aibot-python-sdk`` 建立 WebSocket 长连接；
- 把 SDK 帧映射成扁平帧后交给 ``SessionGateway.ingest``（状态机、契约校验、台账全部复用）；
- 提供真实被动回复出口；
- 明确重连策略与日志，且所有日志都经过 Secret 擦除。

重连策略（与官方"同一机器人同时只能有一条有效长连接，新连接会踢掉旧连接"一致）：

1. 普通断线：SDK 指数退避自动重连，1s → 2s → 4s → … → 30s 上限，次数无限；
2. 收到 ``disconnected_event``（新连接建立、本连接被踢）：**停止自动重连并退出**，
   避免两个实例互相踢；日志提示检查重复进程/另一个部署实例；
3. 认证失败：不无限重试，记 ERROR 后退出（凭据错误重试不会自愈）；
4. 本地单实例锁：同一数据目录只允许一个长连接进程，启动前先抢锁。
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Callable, Mapping

from app.clock import Clock, iso
from app.config.secrets import SecretProvider
from app.errors import AppError
from app.gateway.wecom_frames import (
    IngressFrameError,
    command_of,
    event_type_of,
    frame_to_session_frame,
    request_id_of,
)
from app.gateway.wecom_reply import AibotReplySink

RECONNECT_BASE_MS = 1000
RECONNECT_MAX_MS = 30000
RECONNECT_MAX_ATTEMPTS = -1  # -1 = 无限重连；被新连接踢下线时由 disconnected_event 主动停止
HEARTBEAT_INTERVAL_MS = 30000
DEFAULT_WS_ENDPOINT = "wss://openws.work.weixin.qq.com"


def reconnect_delay_ms(attempt: int) -> int:
    """第 ``attempt`` 次重连前的退避毫秒数（1s 起，30s 封顶）。"""
    if attempt < 1:
        attempt = 1
    return min(RECONNECT_BASE_MS * (2 ** (attempt - 1)), RECONNECT_MAX_MS)


class SafeLogger:
    """包装 SDK 日志，确保 Secret 不以任何形式出现在日志里。

    只做"已知 Secret 值替换"这一件事：SDK 的认证帧不会主动打日志，但异常文本、
    调试日志或未来版本都可能带出 Secret，因此在唯一出口做一次兜底。
    """

    def __init__(self, base: logging.Logger | Any, secret: str | None = None) -> None:
        self._base = base
        self._secret = secret

    def set_secret(self, secret: str | None) -> None:
        self._secret = secret

    def _render(self, message: str, args: tuple[Any, ...]) -> str:
        try:
            text = message % args if args else str(message)
        except Exception:  # noqa: BLE001 - 日志格式化失败不能影响主流程
            text = f"{message} {args!r}"
        if self._secret:
            text = text.replace(self._secret, "***")
        return text

    def debug(self, message: str, *args: Any) -> None:
        self._base.debug(self._render(message, args))

    def info(self, message: str, *args: Any) -> None:
        self._base.info(self._render(message, args))

    def warn(self, message: str, *args: Any) -> None:
        self._base.warning(self._render(message, args))

    def warning(self, message: str, *args: Any) -> None:
        self.warn(message, *args)

    def error(self, message: str, *args: Any) -> None:
        self._base.error(self._render(message, args))

    def exception(self, message: str, *args: Any) -> None:
        # 不输出 traceback：调用栈之外的异常上下文里可能有未预期的值。
        self.error(message, *args)


class SingleInstanceLock:
    """进程级单实例锁（POSIX flock / Windows msvcrt.locking）。

    同一台机器重复启动会让新连接把旧连接踢下线，形成互踢循环。启动前抢本地锁，
    第二个进程直接失败并提示先停掉重复进程。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\n")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            existing = self._read_pid()
            os.close(fd)
            raise AppError(
                "INGRESS_ALREADY_RUNNING",
                f"另一个长连接进程正在运行（{existing}）。同一机器人只能有一个长连接，请先停止重复进程。",
                doc_ref="S1",
            ) from exc

        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"pid={os.getpid()}\n".encode("utf-8"))
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _read_pid(self) -> str:
        try:
            text = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return "pid 未知"
        return text or "pid 未知"


def _mask_identifier(value: str) -> str:
    """日志里只展示可辨识的前缀，不落完整机器人 ID。"""
    text = str(value or "")
    if len(text) <= 8:
        return "***"
    return f"{text[:4]}***{text[-2:]}"


def _stop_running_loop() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.call_soon(loop.stop)


def _event_type_of(frame: Mapping[str, Any]) -> str:
    try:
        return event_type_of(frame)
    except Exception:  # noqa: BLE001
        return ""


class WeComAibotIngress:
    """长连接运行器；``client`` 可注入，便于离线单测。"""

    def __init__(
        self,
        *,
        gateway: Any,
        sink: AibotReplySink,
        settings: Any,
        provider: SecretProvider | None,
        clock: Clock,
        lock_path: str | Path | None = None,
        logger: logging.Logger | Any | None = None,
        client: Any | None = None,
        stop_callback: Callable[[], None] | None = None,
        delivery: Any | None = None,
    ) -> None:
        self.gateway = gateway
        self.sink = sink
        self.settings = settings
        self.provider = provider
        self.clock = clock
        self.delivery = delivery
        self.log = SafeLogger(logger or logging.getLogger("app.gateway.wecom"))
        self.sink.set_logger(self.log)
        self._client = client
        self._stop_callback = stop_callback or _stop_running_loop
        self._lock = SingleInstanceLock(
            lock_path or (Path(settings.runtime_db_path).parent / "wecom-ingress.lock")
        )
        self._reconnect_attempt = 0
        self._stopped = False
        if client is not None:
            self.attach_client(client)

    # --- 装配 ---------------------------------------------------------------

    def attach_client(self, client: Any) -> None:
        self._client = client
        self.sink.attach(client)
        if self.delivery is not None:
            # 上传帧只能复用已认证的长连接；延迟到客户端就绪后再绑定 uploader。
            self.delivery.attach_client(client)

    async def deliver_file(self, frame: Mapping[str, Any], task_id: str) -> Any:
        """把指定任务已归档的 PDF 被动回复出去（A 通道）。

        入口留给"开票成功"那一步调用：拿到 SUCCEEDED + 已归档产物后，
        用触发本次请求的帧调用本方法即可；失败只入 ``pending_notify``，
        不影响任务状态。
        """
        if self.delivery is None:
            raise AppError(
                "MEDIA_DELIVERY_UNAVAILABLE",
                "当前运行入口未装配文件投递服务",
                doc_ref="S10",
            )
        return await self.delivery.deliver_task(frame, task_id)

    def _client_options(self) -> dict[str, Any]:
        """解析 ref 并返回 SDK 选项。只在内存中出现 Secret，不写日志。"""
        if not str(self.settings.corpid or "").strip():
            raise AppError("CFG-5002", "配置缺少 wecom.corpid", doc_ref="§3.4")
        bot_id = str(self.settings.agent_id or "").strip()
        if not bot_id:
            raise AppError("CFG-5002", "配置缺少 wecom.agent_id（智能机器人 Bot ID）", doc_ref="§3.4")
        ref = str(self.settings.wecom_secret_ref or "").strip()
        if not ref:
            raise AppError(
                "CFG-5002",
                "配置缺少 wecom.secret_ref（只写引用名，不写明文）",
                doc_ref="§3.4",
            )
        if self.provider is None:
            raise AppError(
                "CFG-5001",
                f"无法解析凭据引用 {ref!r}：没有可用的 SecretProvider（开发态请加 --allow-env-secrets）",
                doc_ref="§3.4",
            )
        secret = self.provider.get(ref)
        self.log.set_secret(secret)
        return {
            "bot_id": bot_id,
            "secret": secret,
            "reconnect_interval": RECONNECT_BASE_MS,
            "max_reconnect_attempts": RECONNECT_MAX_ATTEMPTS,
            "heartbeat_interval": HEARTBEAT_INTERVAL_MS,
            "ws_url": str(self.settings.wecom_ws_endpoint or ""),
            "logger": self.log,
        }

    def _build_client(self) -> Any:
        try:
            from aibot import WSClient, WSClientOptions
        except ImportError as exc:
            raise AppError(
                "INGRESS_SDK_MISSING",
                "缺少 wecom-aibot-python-sdk，请执行 pip install wecom-aibot-python-sdk",
                doc_ref="S1",
            ) from exc
        options = WSClientOptions(**self._client_options())
        return WSClient(options)

    def register_handlers(self) -> None:
        if self._client is None:
            raise AppError("INGRESS_CLIENT_MISSING", "长连接客户端未初始化", doc_ref="S1")
        self._client.on("connected", self._on_connected)
        self._client.on("authenticated", self._on_authenticated)
        self._client.on("disconnected", self._on_disconnected)
        self._client.on("reconnecting", self._on_reconnecting)
        self._client.on("error", self._on_error)
        self._client.on("message", self._on_message)
        self._client.on("event", self._on_event)
        self._client.on("event.disconnected_event", self._on_disconnected_event)

    def run(self) -> None:
        self._lock.acquire()
        try:
            client = self._client or self._build_client()
            self.attach_client(client)
            self.register_handlers()
            self.log.info(
                "启动企微智能机器人长连接：endpoint=%s bot_id=%s corpid=%s；"
                "重连策略=指数退避 %sms→%sms、次数无限，被新连接踢下线即停止",
                str(self.settings.wecom_ws_endpoint or DEFAULT_WS_ENDPOINT),
                _mask_identifier(str(self.settings.agent_id)),
                str(self.settings.corpid),
                RECONNECT_BASE_MS,
                RECONNECT_MAX_MS,
            )
            client.run()
        finally:
            self._lock.release()

    # --- 连接事件 -----------------------------------------------------------

    def _on_connected(self) -> None:
        self.log.info("长连接已建立，等待认证")

    def _on_authenticated(self) -> None:
        self._reconnect_attempt = 0
        self.log.info("长连接认证成功，开始接收消息")

    def _on_disconnected(self, reason: str) -> None:
        self.log.warn(
            "长连接断开：%s；若为普通网络断线，SDK 将按指数退避自动重连（1s→30s 上限）",
            reason,
        )

    def _on_reconnecting(self, attempt: int) -> None:
        self._reconnect_attempt = int(attempt)
        delay = reconnect_delay_ms(self._reconnect_attempt)
        log = self.log.warn if self._reconnect_attempt <= 5 else self.log.error
        log(
            "长连接第 %s 次重连将在 %sms 后开始（指数退避，30s 封顶）",
            self._reconnect_attempt,
            delay,
        )

    def _on_error(self, error: Exception) -> None:
        text = str(error)
        self.log.error("长连接错误：%s: %s", type(error).__name__, text)
        lowered = text.lower()
        if "authentication failed" in lowered or "认证失败" in text:
            self.log.error(
                "认证失败：不无限重试（重试不会自愈）。请检查 wecom.agent_id 与 "
                "wecom.secret_ref 指向的凭据。"
            )
            self._safe_disconnect()
            self._request_stop()
        elif "max reconnect attempts" in lowered:
            self.log.error("重连次数已耗尽，停止长连接。")
            self._request_stop()

    async def _on_message(self, frame: Mapping[str, Any]) -> None:
        await self.process_frame(frame)

    async def _on_event(self, frame: Mapping[str, Any]) -> None:
        # disconnected_event 由专用处理器接管，避免又当普通事件落一次台账。
        if _event_type_of(frame) == "disconnected_event":
            return
        await self.process_frame(frame)

    async def _on_disconnected_event(self, frame: Mapping[str, Any]) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.log.error(
            "收到 disconnected_event：同一机器人的新连接已建立，本连接被服务端踢下线。"
        )
        self.log.error(
            "为避免双实例互相踢，本进程停止自动重连并退出；"
            "请检查是否有重复启动、另一个部署实例或调试连接。"
        )
        self._safe_disconnect()
        self._request_stop()

    # --- 入站处理 -----------------------------------------------------------

    async def process_frame(self, frame: Mapping[str, Any]) -> Any | None:
        now = iso(self.clock.now())
        try:
            flat = frame_to_session_frame(
                frame,
                corpid=str(self.settings.corpid),
                agent_id=str(self.settings.agent_id),
                received_at=now,
            )
        except IngressFrameError as exc:
            self.log.warn(
                "丢弃无法映射的帧：%s（cmd=%s req_id=%s）",
                exc,
                command_of(frame),
                request_id_of(frame),
            )
            return None

        event_id = flat["msgid"]
        with self.sink.bind(frame, event_id=event_id):
            try:
                result = self.gateway.ingest(flat)
            except Exception as exc:  # noqa: BLE001 - 单条消息失败不能打断长连接
                self.log.error(
                    "入站处理异常（event_id=%s）：%s: %s",
                    event_id,
                    type(exc).__name__,
                    exc,
                )
                return None
            await self.sink.flush()
            # 开票成功点：确认提交返回 SUCCEEDED 且产物已归档时，同帧被动回复 PDF（A 通道）。
            # 必须留在 bind(frame) 里，文件帧要复用同一个 req_id。
            await self._deliver_invoice_file(frame, result)

        self.log.info(
            "入站 event_id=%s chat_type=%s chat_id=%s user_id=%s msg_type=%s "
            "accepted=%s duplicate=%s lane=%s task_id=%s code=%s",
            event_id,
            flat["chattype"],
            flat["chatid"] or "(空)",
            flat["userid"],
            flat["msgtype"],
            result.accepted,
            result.duplicate,
            result.lane,
            result.task_id,
            result.error_code,
        )
        return result

    # --- 内部 ---------------------------------------------------------------

    def _deliverable_task(self, task_id: str) -> Mapping[str, Any] | None:
        """能回传文件的前提：任务已 SUCCEEDED 且登记了 PDF 产物（归档在下一步补齐）。"""
        db = getattr(self.gateway, "db", None)
        pipeline = getattr(self.gateway, "pipeline", None)
        if db is None or pipeline is None:
            return None
        with db.transaction() as tx:
            try:
                task = pipeline.tasks.load(tx, task_id)
            except LookupError:
                return None
        if task.get("state") != "SUCCEEDED" or not task.get("pdf_path"):
            return None
        return task

    async def _deliver_invoice_file(self, frame: Mapping[str, Any], result: Any) -> None:
        """开票成功就回传 PDF；失败绝不改开票结果与状态。

        上传/发送失败由 ``FileDeliveryService`` 自己写 ``pending_notify`` + 审计；
        这里只兜「投递还没开始就失败」的情况（未装配投递、文件缺失等），同样只写审计。
        """
        task_id = getattr(result, "task_id", None)
        if not getattr(result, "accepted", False) or not task_id:
            return
        if self.delivery is None:
            return
        task = self._deliverable_task(str(task_id))
        if task is None:
            return
        # 投递前置：产物必须先归档（与看板「重发 PDF」同一口径）。存档失败只写审计，
        # 这里拿到的任务仍是未归档状态，下面的复检会跳过投递。
        task = self._ensure_archived(str(task_id), task)
        if task is None:
            return
        try:
            delivered = await self.deliver_file(frame, str(task_id))
        except Exception as exc:  # noqa: BLE001 - 回传失败不能影响已开出的票
            self._audit_delivery_skipped(task, exc)
            return
        self.log.info(
            "发票文件回传：task=%s status=%s cache_hit=%s",
            task_id,
            getattr(delivered, "status", "?"),
            getattr(delivered, "cache_hit", "?"),
        )

    def _ensure_archived(
        self, task_id: str, task: Mapping[str, Any]
    ) -> Mapping[str, Any] | None:
        """补一次存档并复检可投递性；存档失败返回 ``None``（跳过投递）。"""
        if task.get("archive_state") == "ARCHIVED":
            return task
        pipeline = getattr(self.gateway, "pipeline", None)
        if pipeline is None:
            return None
        try:
            refreshed = pipeline.ensure_archived(task_id)
        except Exception as exc:  # noqa: BLE001 - 存档失败同样不能影响开票结论
            self._audit_delivery_skipped(task, exc)
            return None
        if refreshed.get("archive_state") != "ARCHIVED" or not refreshed.get("pdf_path"):
            return None
        return refreshed

    def _audit_delivery_skipped(self, task: Mapping[str, Any], exc: Exception) -> None:
        code = str(getattr(exc, "code", type(exc).__name__))
        self.log.error(
            "发票文件回传未开始（task=%s）：%s: %s",
            task.get("task_id"),
            type(exc).__name__,
            exc,
        )
        db = getattr(self.gateway, "db", None)
        ledger = getattr(self.gateway, "ledger", None)
        if db is None or ledger is None:
            return
        with db.transaction() as tx:
            ledger.audit(
                tx,
                at=iso(self.clock.now()),
                actor="system",
                action="media.deliver",
                outcome="error",
                error_code=code,
                trace_id=task.get("trace_id"),
                task_id=str(task.get("task_id") or "") or None,
                event_id=task.get("event_id"),
                corpid=task.get("corpid"),
                chat_id=task.get("chat_id"),
                user_id=task.get("initiator_user_id"),
                lane="system",
                object_type="invoice_task",
                object_id=str(task.get("task_id") or "") or None,
                detail={"stage": "dispatch", "error": type(exc).__name__},
            )

    def _safe_disconnect(self) -> None:
        if self._client is None:
            return
        try:
            self._client.disconnect()
        except Exception as exc:  # noqa: BLE001
            self.log.warn("断开长连接时出错：%s: %s", type(exc).__name__, exc)

    def _request_stop(self) -> None:
        try:
            self._stop_callback()
        except Exception as exc:  # noqa: BLE001
            self.log.warn("停止事件循环失败：%s: %s", type(exc).__name__, exc)
