"""企微智能机器人长连接帧 → 骨架网关使用的扁平帧。

真实帧结构（官方《接收消息》《接收事件》）：

    {
      "cmd": "aibot_msg_callback" | "aibot_event_callback",
      "headers": {"req_id": "..."},
      "body": {
        "msgid": "...", "aibotid": "...",
        "chatid": "仅群聊返回", "chattype": "single|group",
        "from": {"userid": "..."},
        "msgtype": "text|image|mixed|voice|file|video|event|stream",
        "text": {"content": "..."},
        "event": {"eventtype": "enter_chat|..."}
      }
    }

本模块只做字段映射，不做业务判定：拒收策略仍由 ``SessionGateway`` 的契约校验与
入站守卫执行。两个容易被误判成"坏数据"的正常协议点在这里显式处理：

- **单聊没有 chatid**：官方协议规定 ``chatid`` 仅群聊返回。单聊映射为空字符串，
  不抛异常；是否接单由网关按 ``chat_type`` 规则决定。
- **enter_chat 事件没有 chattype/chatid**：官方示例即如此。按"进入单聊会话"语义
  归一为 ``single``。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

# session_event/1 的 msg_type 枚举只有这四种；mixed/voice/video/stream 一律归为
# unsupported，交给契约规则 SESSION_MSG_TYPE_REJECTED 拒收（不下载 media、不入档）。
_ALLOWED_MSG_TYPES = frozenset({"text", "image", "file", "event"})


class IngressFrameError(ValueError):
    """帧缺少构造 SessionEvent 的必要信息（无 msgid 时无法建立幂等键），只能丢弃并记日志。"""


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def event_type_of(frame: Mapping[str, Any]) -> str:
    body = _as_mapping(frame.get("body"))
    return str(_as_mapping(body.get("event")).get("eventtype") or "")


def command_of(frame: Mapping[str, Any]) -> str:
    return str(frame.get("cmd") or "")


def request_id_of(frame: Mapping[str, Any]) -> str:
    return str(_as_mapping(frame.get("headers")).get("req_id") or "")


def frame_to_session_frame(
    frame: Mapping[str, Any],
    *,
    corpid: str,
    agent_id: str,
    received_at: str,
) -> dict[str, Any]:
    """把 SDK 原始帧映射成 ``SessionGateway.ingest`` 接受的扁平帧。

    ``corpid`` 取配置：长连接已用机器人凭据认证，帧内 ``from.corpid`` 不是可信来源。
    ``agent_id`` 优先取帧内 ``aibotid``，缺省回落配置，便于台账追溯。
    """
    if not isinstance(frame, Mapping):
        raise IngressFrameError("帧不是对象")

    body = frame.get("body")
    if not isinstance(body, Mapping):
        raise IngressFrameError("帧缺少 body 对象")

    msgid = str(body.get("msgid") or "").strip()
    if not msgid:
        raise IngressFrameError("帧缺少 msgid，无法建立幂等键")

    event_type = event_type_of(frame)
    raw_msg_type = str(body.get("msgtype") or "")
    msg_type = raw_msg_type if raw_msg_type in _ALLOWED_MSG_TYPES else "unsupported"

    # 官方：chatid 仅群聊返回；单聊为 None/缺失。保留空字符串，不当作错误。
    chat_id = "" if body.get("chatid") is None else str(body.get("chatid"))

    raw_chat_type = str(body.get("chattype") or "")
    if raw_chat_type in ("group", "single"):
        chat_type = raw_chat_type
    elif event_type == "enter_chat":
        # enter_chat 只发生在单聊，官方示例不带 chattype/chatid。
        chat_type = "single"
    elif chat_id:
        chat_type = "group"
    else:
        chat_type = "single"

    user_id = str(_as_mapping(body.get("from")).get("userid") or "")

    text = ""
    if msg_type == "text":
        text_obj = body.get("text")
        if isinstance(text_obj, Mapping):
            text = str(text_obj.get("content") or "").strip()

    req_id = request_id_of(frame) or f"req-{msgid}"
    raw_hash = hashlib.sha256(
        json.dumps(frame, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()

    return {
        "msgid": msgid,
        "corpid": str(corpid),
        "agent_id": str(body.get("aibotid") or agent_id or ""),
        "chatid": chat_id,
        "chattype": chat_type,
        "userid": user_id,
        "text": text,
        "msgtype": msg_type,
        "source": "ws",
        "received_at": received_at,
        "reply_token": req_id,
        "raw_hash": raw_hash,
        # 仅供运行器日志/跳过分发，``build_event`` 会忽略这两个键。
        "eventtype": event_type,
        "cmd": command_of(frame),
    }
