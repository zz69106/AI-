"""uploadMedia 三步（init → chunk × N → finish）的 Python 复刻。

背景（m0-probe 已查实）：

- 官方 Python SDK ``wecom-aibot-python-sdk`` 1.0.2 **没有** ``upload_media``，
  只有 Node SDK 有 ``uploadMedia()``；
- 三步全部走 WebSocket 帧，不是 REST：

  1. ``aibot_upload_media_init``   body ``{type, filename, total_size, total_chunks, md5}``
     → ``body.upload_id``
  2. ``aibot_upload_media_chunk``  body ``{upload_id, chunk_index, base64_data}``
     每片 Base64 编码前 ≤ 512KB，最多 100 片（本地校验）
  3. ``aibot_upload_media_finish`` body ``{upload_id}``
     → ``body.media_id`` / ``type`` / ``created_at``

- 拿到 media_id 后，被动回复文件用 ``aibot_respond_msg``
  ``{msgtype: "file", file: {media_id}}``（见 ``AibotReplySink.send_file``）。

**未确认项一律做成开关**（真机实测步骤见 docs/S10-发票文件回传.md）：

- U1 ``chunk_index`` 基址：默认 0（与 Node 实现一致），可切 1；
- U2 ``md5`` 是否必填：默认发送，可关；
- U3 100 片 / ~50MB 是否服务端硬限制：本地按 ``max_chunks`` 拦截，可调；
- U4 ``media_id`` 有效期：投递服务默认按 3 天缓存，可调；
- U5 单分片 512KB 是否服务端上限：默认 512KB；调大直接拒绝（不拿服务端做实验）；
- U6 是否存在 REST 上传：未发现，本模块只走 WS 帧。

错误分类（供投递服务决定"重试"还是"参数错误"）：

- 网络/超时/连接断开 → 可重试；
- 服务端 ``errcode`` 命中 ``RETRYABLE_ERRCODES``（频率限制、临时系统错误）→ 可重试；
- 参数/权限/文件格式类 ``errcode``，以及本地校验失败 → 不可重试；
- 未知 ``errcode`` → 按不可重试处理（避免对参数错误盲目重试烧配额），
  交给 ``pending_notify`` 人工重发。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol

CMD_INIT = "aibot_upload_media_init"
CMD_CHUNK = "aibot_upload_media_chunk"
CMD_FINISH = "aibot_upload_media_finish"

CHUNK_SIZE = 512 * 1024          # Base64 编码前每片字节数（与 Node SDK 常量一致，U5）
MAX_CHUNKS = 100                 # Node SDK 本地校验值，约 50MB（U3）
MEDIA_TTL_SECONDS = 3 * 24 * 3600  # 官方注释「3 天」（U4，未真机确认）

# 可重试的服务端错误码：频率限制 / token 过期 / 系统繁忙
RETRYABLE_ERRCODES = frozenset({-1, 42001, 45009})
# 明确不可重试：凭据、权限、IP 白名单、文件限制
FATAL_ERRCODES = frozenset({40001, 40003, 40013, 48001, 60020, 853000, 86003})

_ERROR_CODE_PREFIX = "MEDIA_"

# 判定网络类异常的关键词（SDK 文案不稳定，异常类型与关键词都要看）
_NETWORK_KEYWORDS = (
    "timeout",
    "timed out",
    "ack timeout",
    "not connected",
    "websocket",
    "connection",
    "connect",
    "broken pipe",
    "econnreset",
    "econnrefused",
    "reset by peer",
    "temporarily",
    "unavailable",
)


class UploadFrameSender(Protocol):
    """发一帧 uploadMedia 请求并等回执（注入点，便于单测）。"""

    async def send_upload_frame(
        self, cmd: str, body: Mapping[str, Any]
    ) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class UploadOptions:
    """三步上传的可调参数；默认值对齐 Node SDK。"""

    chunk_size: int = CHUNK_SIZE
    max_chunks: int = MAX_CHUNKS
    chunk_index_base: int = 0
    include_md5: bool = True
    max_attempts: int = 3
    retry_backoff_seconds: float = 0.5

    def validate(self) -> None:
        if self.chunk_size <= 0:
            raise MediaUploadError(
                "MEDIA_CHUNK_SIZE_INVALID",
                f"分片大小必须为正：{self.chunk_size}",
                retryable=False,
                stage="config",
            )
        if self.chunk_size > CHUNK_SIZE:
            # U5 未确认服务端上限；不在生产路径上试探，直接按 Node 常量拒绝。
            raise MediaUploadError(
                "MEDIA_CHUNK_SIZE_UNSUPPORTED",
                f"分片 {self.chunk_size} 字节超过已确认口径 {CHUNK_SIZE}（U5 未确认，拒绝调大）",
                retryable=False,
                stage="config",
            )
        if self.chunk_index_base not in (0, 1):
            raise MediaUploadError(
                "MEDIA_CHUNK_INDEX_BASE_INVALID",
                f"chunk_index 基址只支持 0 / 1，收到 {self.chunk_index_base}",
                retryable=False,
                stage="config",
            )
        if self.max_chunks <= 0 or self.max_chunks > MAX_CHUNKS:
            raise MediaUploadError(
                "MEDIA_MAX_CHUNKS_INVALID",
                f"max_chunks 必须在 1..{MAX_CHUNKS} 之间，收到 {self.max_chunks}",
                retryable=False,
                stage="config",
            )
        if self.max_attempts < 1:
            raise MediaUploadError(
                "MEDIA_MAX_ATTEMPTS_INVALID",
                f"max_attempts 必须 ≥ 1，收到 {self.max_attempts}",
                retryable=False,
                stage="config",
            )


@dataclass(frozen=True)
class UploadedMedia:
    media_id: str
    media_type: str
    created_at: str | None
    upload_id: str
    total_size: int
    total_chunks: int
    md5: str


class MediaUploadError(Exception):
    """上传失败；``retryable`` 决定进重试还是当参数错误处理。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool,
        stage: str,
        errcode: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        self.code = code if code.startswith(_ERROR_CODE_PREFIX) else f"MEDIA_{code}"
        self.message = message
        self.retryable = retryable
        self.stage = stage
        self.errcode = errcode
        self.detail = dict(detail or {})
        super().__init__(f"[{self.code}] {message}")


def extract_errcode(text: Any) -> str | None:
    """从异常文本/响应里提取 ``errcode``（兼容 ``errcode=40013`` 与 dict）。"""
    if isinstance(text, Mapping):
        value = text.get("errcode")
        return None if value is None else str(value)
    raw = str(text or "")
    marker = "errcode="
    index = raw.find(marker)
    if index < 0:
        return None
    tail = raw[index + len(marker):]
    digits = []
    for char in tail:
        if char.isdigit() or (char == "-" and not digits):
            digits.append(char)
        else:
            break
    return "".join(digits) or None


def _is_retryable_errcode(errcode: str | None) -> bool:
    if errcode is None:
        return False
    try:
        return int(errcode) in RETRYABLE_ERRCODES
    except ValueError:
        return False


def is_retryable_exception(exc: BaseException) -> bool:
    """网络类异常可重试；带明确 errcode 的按错误码判定。"""
    errcode = extract_errcode(exc)
    if errcode is not None:
        return _is_retryable_errcode(errcode)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    text = str(exc).lower()
    return any(keyword in text for keyword in _NETWORK_KEYWORDS)


def as_media_error(exc: BaseException, *, stage: str) -> MediaUploadError:
    """把任意异常收敛成 ``MediaUploadError``（保留 errcode 与可重试标记）。"""
    if isinstance(exc, MediaUploadError):
        return exc
    errcode = extract_errcode(exc)
    retryable = is_retryable_exception(exc)
    code = "MEDIA_UPLOAD_RETRYABLE" if retryable else "MEDIA_UPLOAD_REJECTED"
    detail: dict[str, Any] = {"exc": type(exc).__name__}
    if errcode is not None:
        detail["errcode"] = errcode
    return MediaUploadError(
        code,
        f"{stage} 失败：{type(exc).__name__}: {exc}",
        retryable=retryable,
        stage=stage,
        errcode=errcode,
        detail=detail,
    )


def split_chunks(data: bytes, chunk_size: int = CHUNK_SIZE) -> list[bytes]:
    """按 ``chunk_size`` 切分；空文件返回空列表（由调用方拒绝）。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须为正")
    return [data[offset : offset + chunk_size] for offset in range(0, len(data), chunk_size)]


def _body_of(ack: Mapping[str, Any]) -> Mapping[str, Any]:
    body = ack.get("body")
    return body if isinstance(body, Mapping) else {}


def _default_req_id(cmd: str) -> str:
    try:
        from aibot import generate_req_id  # type: ignore

        return str(generate_req_id(cmd))
    except Exception:  # noqa: BLE001 - 未安装 SDK 时用等价格式
        return f"{cmd}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


class AibotUploadFrames:
    """把 ``MediaUploader`` 接到官方 Python SDK 的 WebSocket 通道。

    官方 1.0.2 没有公开上传方法，只能发原始帧：
    ``client._ws_manager.send_reply(req_id, body, cmd)``（m0-probe P4 已验证可用）。
    升级 SDK 后若私有属性改名，这里会在构造/首次调用时明确报错，不会静默降级。
    """

    def __init__(
        self,
        client: Any,
        *,
        req_id_factory: Callable[[str], str] | None = None,
    ) -> None:
        self._client = client
        self._req_id_factory = req_id_factory or _default_req_id

    async def send_upload_frame(
        self, cmd: str, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        manager = getattr(self._client, "_ws_manager", None)
        if manager is None or not hasattr(manager, "send_reply"):
            raise MediaUploadError(
                "MEDIA_UPLOAD_SDK_UNSUPPORTED",
                "当前 SDK 客户端没有 _ws_manager.send_reply，无法发送 uploadMedia 帧",
                retryable=False,
                stage="sdk",
            )
        req_id = self._req_id_factory(cmd)
        ack = await manager.send_reply(req_id, dict(body), cmd)
        return ack if isinstance(ack, Mapping) else {}


class MediaUploader:
    """三步上传；每个阶段都按「可重试/不可重试」分类处理。"""

    def __init__(
        self,
        frames: UploadFrameSender,
        *,
        options: UploadOptions | None = None,
        sleep: Callable[[float], Any] | None = None,
        logger: logging.Logger | Any | None = None,
    ) -> None:
        self.frames = frames
        self.options = options or UploadOptions()
        self.options.validate()
        self._sleep = sleep or asyncio.sleep
        self.log = logger or logging.getLogger("app.gateway.wecom.media")

    async def upload(
        self, data: bytes, filename: str, *, media_type: str = "file"
    ) -> UploadedMedia:
        if not data:
            raise MediaUploadError(
                "MEDIA_FILE_EMPTY", "文件内容为空，拒绝上传", retryable=False, stage="prepare"
            )
        name = str(filename or "").strip()
        if not name:
            raise MediaUploadError(
                "MEDIA_FILENAME_EMPTY", "缺少文件名", retryable=False, stage="prepare"
            )
        if media_type not in ("file", "image", "voice", "video"):
            raise MediaUploadError(
                "MEDIA_TYPE_UNSUPPORTED",
                f"素材类型只支持 file/image/voice/video，收到 {media_type!r}",
                retryable=False,
                stage="prepare",
            )

        chunks = split_chunks(data, self.options.chunk_size)
        if len(chunks) > self.options.max_chunks:
            raise MediaUploadError(
                "MEDIA_FILE_TOO_LARGE",
                f"文件需 {len(chunks)} 片，超过上限 {self.options.max_chunks} 片"
                f"（约 {self.options.max_chunks * self.options.chunk_size // (1024 * 1024)}MB，U3 未确认）",
                retryable=False,
                stage="prepare",
                detail={"total_chunks": len(chunks), "max_chunks": self.options.max_chunks},
            )

        md5_hex = hashlib.md5(data).hexdigest()
        init_body: dict[str, Any] = {
            "type": media_type,
            "filename": name,
            "total_size": len(data),
            "total_chunks": len(chunks),
        }
        if self.options.include_md5:
            init_body["md5"] = md5_hex

        init_ack = await self._call_with_retry(CMD_INIT, init_body, stage="init")
        upload_id = str(_body_of(init_ack).get("upload_id") or "")
        if not upload_id:
            raise MediaUploadError(
                "MEDIA_UPLOAD_NO_UPLOAD_ID",
                "init 回执缺少 body.upload_id，无法继续分片",
                retryable=False,
                stage="init",
                detail={"ack_keys": sorted(str(key) for key in init_ack)},
            )
        self._verify_md5(init_ack, md5_hex, stage="init")

        total = len(chunks)
        for index, chunk in enumerate(chunks):
            chunk_index = index + self.options.chunk_index_base
            body = {
                "upload_id": upload_id,
                "chunk_index": chunk_index,
                "base64_data": base64.b64encode(chunk).decode("ascii"),
            }
            await self._call_with_retry(
                CMD_CHUNK, body, stage=f"chunk[{chunk_index}]"
            )
            self.log.debug(
                "uploadMedia 分片 %s/%s 完成（chunk_index=%s，%s 字节）",
                index + 1,
                total,
                chunk_index,
                len(chunk),
            )

        finish_ack = await self._call_with_retry(
            CMD_FINISH, {"upload_id": upload_id}, stage="finish"
        )
        self._verify_md5(finish_ack, md5_hex, stage="finish")
        body = _body_of(finish_ack)
        media_id = str(body.get("media_id") or "")
        if not media_id:
            raise MediaUploadError(
                "MEDIA_UPLOAD_NO_MEDIA_ID",
                "finish 回执缺少 body.media_id",
                retryable=False,
                stage="finish",
                detail={"ack_keys": sorted(str(key) for key in finish_ack)},
            )
        return UploadedMedia(
            media_id=media_id,
            media_type=str(body.get("type") or media_type),
            created_at=None if body.get("created_at") is None else str(body.get("created_at")),
            upload_id=upload_id,
            total_size=len(data),
            total_chunks=total,
            md5=md5_hex,
        )

    async def _call_with_retry(
        self, cmd: str, body: Mapping[str, Any], *, stage: str
    ) -> Mapping[str, Any]:
        attempt = 0
        while True:
            attempt += 1
            try:
                ack = await self.frames.send_upload_frame(cmd, body)
            except MediaUploadError:
                raise
            except Exception as exc:  # noqa: BLE001 - 统一分类后再决定是否重试
                error = as_media_error(exc, stage=stage)
                if not error.retryable or attempt >= self.options.max_attempts:
                    raise error from exc
                await self._backoff(stage, attempt, error)
                continue

            errcode = extract_errcode(ack)
            if errcode in (None, "0"):
                return ack
            retryable = _is_retryable_errcode(errcode)
            errmsg = str(ack.get("errmsg") or "")
            error = MediaUploadError(
                "MEDIA_UPLOAD_RETRYABLE" if retryable else "MEDIA_UPLOAD_REJECTED",
                f"{stage} 回执失败 errcode={errcode} errmsg={errmsg or '(空)'}",
                retryable=retryable,
                stage=stage,
                errcode=errcode,
                detail={"errmsg": errmsg},
            )
            if not retryable or attempt >= self.options.max_attempts:
                raise error
            await self._backoff(stage, attempt, error)

    async def _backoff(self, stage: str, attempt: int, error: MediaUploadError) -> None:
        delay = max(0.0, float(self.options.retry_backoff_seconds) * attempt)
        self.log.warning(
            "uploadMedia %s 第 %s 次失败（%s），%.2fs 后重试",
            stage,
            attempt,
            error.code,
            delay,
        )
        result = self._sleep(delay)
        # 允许注入同步 sleep（单测）或真正的 asyncio.sleep。
        if inspect.isawaitable(result):
            await result

    def _verify_md5(self, ack: Mapping[str, Any], expected: str, *, stage: str) -> None:
        """服务端若回显 md5 就校验；没回显不当作失败（U2 未确认）。"""
        candidates = [ack.get("md5")]
        body = ack.get("body")
        if isinstance(body, Mapping):
            candidates.append(body.get("md5"))
        for value in candidates:
            if value in (None, ""):
                continue
            if str(value).lower() != expected:
                raise MediaUploadError(
                    "MEDIA_UPLOAD_MD5_MISMATCH",
                    f"{stage} 回执 md5={value} 与本地 {expected} 不一致，拒绝使用该 media_id",
                    retryable=False,
                    stage=stage,
                    detail={"expected": expected, "actual": str(value)},
                )
