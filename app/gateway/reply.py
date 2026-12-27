"""被动回复类型与出口（§2.1：一次回调只发一条最终消息）。

骨架只提供控制台出口；真实出口（企微长连接被动回复）属 M1 实现，
替换 ``ReplySink`` 即可，业务层不感知通道。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Reply:
    text: str
    kind: str = "text"          # text / file / none
    task_id: str | None = None


class ReplySink(Protocol):
    def send(self, reply: Reply) -> None: ...


class ConsoleReplySink:
    """演示用：直接打印（模拟"群里的那一条回复"）。"""

    def send(self, reply: Reply) -> None:
        print(f"[回复] {reply.text}")
