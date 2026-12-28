"""企微长连接的被动回复出口。

约束（沿用现有系统红线）：

- 只能被动回复：所有发送都透传回调帧的 ``headers.req_id``；
- 一次回调只发一条最终消息：``reply_stream`` 只调用一帧 ``finish=True``，
  没有中间帧，不开启流式刷新；
- 业务层只依赖 ``ReplySink`` 协议，不感知通道。每个入站帧处理前用 ``bind`` 绑定
  上下文（contextvar，天然隔离并发任务），处理后 ``flush`` 一次性发出。
"""

from __future__ import annotations

import contextvars
import logging
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Protocol

from app.gateway.reply import Reply


class AibotReplyClient(Protocol):
    async def reply_stream(
        self,
        frame: Mapping[str, Any],
        stream_id: str,
        content: str,
        finish: bool = False,
        **kwargs: Any,
    ) -> Any: ...

    async def reply(
        self,
        frame: Mapping[str, Any],
        body: Mapping[str, Any],
        cmd: str | None = None,
    ) -> Any: ...


@dataclass
class _ReplyContext:
    frame: Mapping[str, Any]
    event_id: str
    replies: list[Reply] = field(default_factory=list)


class AibotReplySink:
    """把网关产出的 ``Reply`` 通过长连接回给企微。"""

    def __init__(
        self,
        client: AibotReplyClient | None = None,
        logger: logging.Logger | Any | None = None,
    ) -> None:
        self._client = client
        self._logger = logger or logging.getLogger("app.gateway.wecom")
        self._context: contextvars.ContextVar[_ReplyContext | None] = contextvars.ContextVar(
            "aibot_reply_context", default=None
        )

    def attach(self, client: AibotReplyClient) -> None:
        self._client = client

    def set_logger(self, logger: logging.Logger | Any) -> None:
        """与运行器共用同一个 Secret 擦除日志出口。"""
        self._logger = logger

    @contextmanager
    def bind(self, frame: Mapping[str, Any], *, event_id: str) -> Iterator[None]:
        token = self._context.set(_ReplyContext(frame=frame, event_id=event_id))
        try:
            yield
        finally:
            self._context.reset(token)

    def send(self, reply: Reply) -> None:
        context = self._context.get()
        if context is None:
            self._logger.error("被动回复缺少帧上下文，已丢弃（task=%s）", reply.task_id)
            return
        context.replies.append(reply)

    async def flush(self) -> int:
        """发出当前帧排队的回复；返回成功发送条数。"""
        context = self._context.get()
        if context is None or not context.replies:
            return 0
        if self._client is None:
            self._logger.error("未绑定长连接客户端，无法发送回复（event_id=%s）", context.event_id)
            return 0

        delivered = 0
        for reply in context.replies:
            if reply.kind == "file":
                if not reply.media_id:
                    self._logger.warning(
                        "文件回复缺少 media_id，已跳过（event_id=%s）", context.event_id
                    )
                    continue
                try:
                    await self.send_file(context.frame, reply.media_id)
                except Exception as exc:  # noqa: BLE001 - 与文本一样：通道失败只记日志
                    self._logger.error(
                        "文件被动回复失败（event_id=%s）：%s: %s",
                        context.event_id,
                        type(exc).__name__,
                        exc,
                    )
                else:
                    delivered += 1
                continue
            if reply.kind != "text":
                self._logger.warning(
                    "S1 只发送文本被动回复，跳过 kind=%s（event_id=%s）",
                    reply.kind,
                    context.event_id,
                )
                continue
            try:
                # 单帧 finish=True：既是最终结果，也不触发后续流式刷新回调。
                await self._client.reply_stream(
                    context.frame,
                    f"stream-{uuid.uuid4().hex}",
                    reply.text,
                    finish=True,
                )
            except Exception as exc:  # noqa: BLE001 - 通道失败只记日志，不回滚已落库事实
                self._logger.error(
                    "被动回复发送失败（event_id=%s）：%s: %s",
                    context.event_id,
                    type(exc).__name__,
                    exc,
                )
            else:
                delivered += 1
        context.replies.clear()
        return delivered

    async def send_file(self, frame: Mapping[str, Any], media_id: str) -> Any:
        """被动回复一个文件消息（``aibot_respond_msg`` + ``msgtype=file``）。

        与文本回复共用同一个 ``headers.req_id``：仍然是"对这条消息的被动回复"，
        不打开主动发送能力，也不受主动发送的会话范围限制。
        回执 ``errcode != 0`` 直接抛错，交给投递服务决定重试/入队。
        """
        if self._client is None:
            raise RuntimeError("未绑定长连接客户端，无法发送文件")
        reply = getattr(self._client, "reply", None)
        if reply is None:
            raise RuntimeError("当前长连接客户端没有 reply()，无法被动回复文件")
        ack = await reply(frame, {"msgtype": "file", "file": {"media_id": media_id}})
        if isinstance(ack, Mapping):
            errcode = ack.get("errcode", 0)
            if errcode not in (0, None):
                raise RuntimeError(
                    f"文件被动回复失败 errcode={errcode} errmsg={ack.get('errmsg') or ''}"
                )
        return ack
