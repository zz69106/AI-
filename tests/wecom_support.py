"""S1 长连接测试的公共装配（不属于被测代码）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from app.gateway.wecom_ingress import WeComAibotIngress
from app.gateway.wecom_reply import AibotReplySink

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "wecom"


def load_frame(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeAibotClient:
    """模拟 SDK 的最小接口：注册事件、单帧被动回复、断开。"""

    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}
        self.replies: list[dict[str, Any]] = []
        self.disconnected = False

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def reply_stream(
        self,
        frame: Mapping[str, Any],
        stream_id: str,
        content: str,
        finish: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.replies.append(
            {
                "frame": frame,
                "stream_id": stream_id,
                "content": content,
                "finish": finish,
            }
        )
        return {"errcode": 0}

    def disconnect(self) -> None:
        self.disconnected = True


def make_ingress(
    app: Any,
    sink: AibotReplySink,
    client: FakeAibotClient,
    **kwargs: Any,
) -> WeComAibotIngress:
    ingress = WeComAibotIngress(
        gateway=app.gateway,
        sink=sink,
        settings=app.settings,
        provider=app.secrets,
        clock=app.clock,
        client=client,
        **kwargs,
    )
    ingress.attach_client(client)
    return ingress
