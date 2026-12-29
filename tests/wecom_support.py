"""S1 长连接测试的公共装配（不属于被测代码）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from app.clock import iso
from app.gateway.wecom_ingress import WeComAibotIngress
from app.gateway.wecom_reply import AibotReplySink

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "wecom"
FIXTURE_GROUP_CHAT_ID = "FIXTURE_CHAT_GROUP_0001"


def bind_fixture_group(app: Any) -> None:
    """给长连接样本群绑两家主体：解析为 N，保持既有「手点主体」用例。"""
    now = iso(app.clock.now())
    tenant = app.settings.tenant_id
    with app.db.transaction() as tx:
        for org_id, name, tax_no in (
            ("org-1", "杭州示例科技有限公司", "91330100MA2ABCDE1X"),
            ("org-test-2", "杭州第二示例有限公司", "91330100MA2TEST02X"),
        ):
            app.orgs.upsert(
                tx,
                tenant_id=tenant,
                org_id=org_id,
                seller_name=name,
                seller_tax_no=tax_no,
                default_invoice_type="数电普票",
                now=now,
            )
            app.bindings.add_org(
                tx,
                tenant_id=tenant,
                chat_type="group",
                chat_id=FIXTURE_GROUP_CHAT_ID,
                org_id=org_id,
                created_by="test",
                now=now,
            )



def load_frame(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeWsManager:
    """模拟 SDK 的私有上传通道（P4 实测的那条：send_reply(req_id, body, cmd)）。"""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def send_reply(self, req_id: str, body: Mapping[str, Any], cmd: str) -> dict[str, Any]:
        self.frames.append({"req_id": req_id, "body": dict(body), "cmd": cmd})
        if cmd == "aibot_upload_media_init":
            return {"errcode": 0, "body": {"upload_id": "upload-integration"}}
        if cmd == "aibot_upload_media_finish":
            return {"errcode": 0, "body": {"media_id": "media-integration", "type": "file"}}
        return {"errcode": 0}


class FakeAibotClient:
    """模拟 SDK 的最小接口：注册事件、单帧被动回复、上传、断开。"""

    def __init__(self) -> None:
        self.handlers: dict[str, Any] = {}
        self.replies: list[dict[str, Any]] = []
        self.raw_replies: list[dict[str, Any]] = []
        self.disconnected = False
        self._ws_manager = FakeWsManager()

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def reply(
        self,
        frame: Mapping[str, Any],
        body: Mapping[str, Any],
        cmd: str | None = None,
    ) -> dict[str, Any]:
        self.raw_replies.append({"frame": frame, "body": dict(body), "cmd": cmd})
        return {"errcode": 0}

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
    bind_fixture_group(app)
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
