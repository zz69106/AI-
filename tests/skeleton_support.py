"""骨架测试的公共装配（不属于被测代码）。"""

from __future__ import annotations

import copy
import datetime as dt
import json
import secrets
from pathlib import Path

from app.clock import FixedClock, iso
from app.config.signature import load_key_file, sign_file
from app.main import App, boot
from tests.model_support import DefaultTestModel

TEMPLATE = Path(__file__).resolve().parents[1] / "config" / "config.example.json"


def clock() -> FixedClock:
    return FixedClock(dt.datetime(2026, 12, 27, 6, 0, tzinfo=dt.timezone.utc))


def write_config(
    tmp_path: Path, patch=None, lemon: dict | None = None
) -> tuple[Path, Path]:
    document = copy.deepcopy(json.loads(TEMPLATE.read_text(encoding="utf-8")))
    document["tenant_id"] = "tenant-test"
    document["wecom"]["corpid"] = "ww-test-corp"
    document["storage"]["local_runtime"]["path"] = str(tmp_path / "runtime.db")
    document["storage"]["local_archive"]["path"] = str(tmp_path / "archive")
    if patch is not None:
        patch(document)
    if lemon is not None:
        document.setdefault("lemon", {}).update(lemon)

    config_path = tmp_path / "test.config.json"
    config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    key_path = tmp_path / "test.config.key"
    key_path.write_text(secrets.token_bytes(32).hex() + "\n", encoding="utf-8")
    sign_file(config_path, load_key_file(key_path))
    return config_path, key_path


def make_app(
    tmp_path: Path,
    sink=None,
    *,
    model=None,
    tools=None,
    allow_env_secrets: bool = False,
    patch=None,
    lemon: dict | None = None,
    **boot_kwargs,
) -> App:
    """装配一个测试用 App；``patch`` 改配置文档，``lemon`` 只改 ``lemon`` 段，``boot_kwargs`` 透传。"""
    config_path, key_path = write_config(tmp_path, patch=patch, lemon=lemon)
    return boot(
        config_path,
        key_file=key_path,
        allow_env_secrets=allow_env_secrets,
        clock=clock(),
        sink=sink,
        model_client=model or DefaultTestModel(),
        invoice_tools=tools,
        **boot_kwargs,
    )


class RecordingSink:
    def __init__(self) -> None:
        self.replies: list = []

    def send(self, reply) -> None:
        self.replies.append(reply)


def frame(text: str, *, msgid: str = "msg-1", chattype: str = "group", msgtype: str = "text") -> dict:
    return {
        "msgid": msgid,
        "corpid": "ww-test-corp",
        "agent_id": "1000002",
        # 官方协议：chatid 仅群聊返回；单聊恒为空字符串。
        "chatid": "" if chattype == "single" else "chat-1",
        "chatname": "测试群",
        "chattype": chattype,
        "userid": "zhangsan",
        "username": "张三",
        "text": text,
        "msgtype": msgtype,
        "source": "ws",
        "received_at": iso(clock().now()),
    }


ORDER_TEXT = "给杭州测试贸易有限公司（税号 91330100MA2TEST01X）开一张 1000 元的数电普票，服务费"


def seed_org(app: App, org_id: str = "org-1") -> str:
    """种一个主体，并把测试群 ``chat-1`` 绑到「两家」主体。

    绑两家是有意的：解析结果会是 N（需要手点），既有测试仍可走
    ``issue_ticket → redeem_ticket`` 的手动流程；只绑一家会触发自动定主体，
    那属于新增的绑定测试要单独覆盖的路径。
    """
    second = "org-test-2" if org_id != "org-test-2" else "org-test-1"
    now = iso(clock().now())
    with app.db.transaction() as tx:
        app.orgs.upsert(
            tx,
            tenant_id=app.settings.tenant_id,
            org_id=org_id,
            seller_name="杭州示例科技有限公司",
            seller_tax_no="91330100MA2ABCDE1X",
            default_invoice_type="数电普票",
            now=now,
        )
        app.orgs.upsert(
            tx,
            tenant_id=app.settings.tenant_id,
            org_id=second,
            seller_name="杭州第二示例有限公司",
            seller_tax_no="91330100MA2TEST02X",
            default_invoice_type="数电普票",
            now=now,
        )
        for item in (org_id, second):
            app.bindings.add_org(
                tx,
                tenant_id=app.settings.tenant_id,
                chat_type="group",
                chat_id="chat-1",
                org_id=item,
                created_by="test",
                now=now,
            )
    return org_id
