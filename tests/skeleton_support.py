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

TEMPLATE = Path(__file__).resolve().parents[1] / "config" / "config.example.json"


def clock() -> FixedClock:
    # 固定时钟必须晚于真实 now：凭证 TTL 校验用真实时钟比较 expire_at，
    # 写死在过去会让「兑换」在运行当天就判过期（测试时间炸弹）。
    return FixedClock(dt.datetime(2030, 6, 1, 6, 0, tzinfo=dt.timezone.utc))


def write_config(tmp_path: Path, lemon: dict | None = None) -> tuple[Path, Path]:
    document = copy.deepcopy(json.loads(TEMPLATE.read_text(encoding="utf-8")))
    document["tenant_id"] = "tenant-test"
    document["wecom"]["corpid"] = "ww-test-corp"
    document["storage"]["local_runtime"]["path"] = str(tmp_path / "runtime.db")
    document["storage"]["local_archive"]["path"] = str(tmp_path / "archive")
    if lemon is not None:
        document.setdefault("lemon", {}).update(lemon)

    config_path = tmp_path / "test.config.json"
    config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    key_path = tmp_path / "test.config.key"
    key_path.write_text(secrets.token_bytes(32).hex() + "\n", encoding="utf-8")
    sign_file(config_path, load_key_file(key_path))
    return config_path, key_path


def make_app(tmp_path: Path, sink=None, *, lemon: dict | None = None, **boot_kwargs) -> App:
    config_path, key_path = write_config(tmp_path, lemon=lemon)
    return boot(config_path, key_file=key_path, clock=clock(), sink=sink, **boot_kwargs)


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
        "chatid": "chat-1",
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
    with app.db.transaction() as tx:
        app.orgs.upsert(
            tx,
            tenant_id=app.settings.tenant_id,
            org_id=org_id,
            seller_name="杭州示例科技有限公司",
            seller_tax_no="91330100MA2ABCDE1X",
            default_invoice_type="数电普票",
            now=iso(clock().now()),
        )
    return org_id
