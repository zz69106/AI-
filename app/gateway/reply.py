"""被动回复类型与出口（§2.1：一次回调只发一条最终消息）。

``Reply`` 是业务层与通道层之间唯一的消息描述：

- ``kind="text"``：普通文本（``text`` 字段）；
- ``kind="file"``：文件（``media_id`` 字段，由网关层先 uploadMedia 换到）；
- ``kind="none"``：不发。

业务层只产出 ``Reply``，不感知长连接；真实出口见 ``app/gateway/wecom_reply.py``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Reply:
    text: str
    kind: str = "text"          # text / file / none
    task_id: str | None = None
    # 仅 kind="file" 使用：uploadMedia 三步拿到的临时素材 ID。
    media_id: str | None = None


class ReplySink(Protocol):
    def send(self, reply: Reply) -> None: ...


class ConsoleReplySink:
    """演示用：直接打印（模拟"群里的那一条回复"）。"""

    def send(self, reply: Reply) -> None:
        if reply.kind == "file":
            print(f"[回复] 文件 media_id={reply.media_id or '(空)'} task={reply.task_id}")
            return
        print(f"[回复] {reply.text}")
