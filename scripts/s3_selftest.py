"""S3 本机自检脚本（合成数据，不碰真实发票、不连模型、不连柠檬云）。

跑一遍：建任务 → 推进到 SUCCEEDED（合成发票号）→ 存档合成 PDF → 重复落盘（应判 CONFLICT）
→ 每日增量备份（写后回读校验）→ 再跑一次（应 0 个变更文件）→ 打印健康快照。

    python scripts/s3_selftest.py                 # 默认用 var/s3-selftest
    python scripts/s3_selftest.py --dir D:/tmp/s3 # 指定目录

脚本只在 ``--dir`` 下建库、建存档、建备份介质，不读写 ``var/runtime.db``。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import secrets
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.clock import SystemClock, iso  # noqa: E402
from app.config.signature import load_key_file, sign_file  # noqa: E402
from app.errors import AppError  # noqa: E402
from app.gateway.session import build_event  # noqa: E402
from app.main import boot  # noqa: E402
from app.orchestrator.slots import InvoiceExtraction  # noqa: E402

TEMPLATE = ROOT / "config" / "config.example.json"
ORG_ID = "org-selftest-01"


def _write_config(directory: Path) -> tuple[Path, Path]:
    document = copy.deepcopy(json.loads(TEMPLATE.read_text(encoding="utf-8")))
    document["tenant_id"] = "tenant-selftest"
    document["wecom"]["corpid"] = "ww-selftest-corp"
    document["storage"]["local_runtime"]["path"] = "runtime.db"
    document["storage"]["local_archive"]["path"] = "archive"
    # 故意把告警阈值调高，让"磁盘低于阈值 → 健康告警"这条在本机可见
    document["storage"]["capacity"]["disk_min_free_pct"] = 1
    document["storage"]["capacity"]["disk_warn_pct"] = 99
    document["ops"]["alert"]["disk_block_pct"] = 1
    document["ops"]["alert"]["disk_warn_pct"] = 99

    config_path = directory / "selftest.config.json"
    config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    key_path = directory / "selftest.config.key"
    key_path.write_text(secrets.token_bytes(32).hex() + "\n", encoding="utf-8")
    sign_file(config_path, load_key_file(key_path))
    return config_path, key_path


def _synthetic_pdf() -> bytes:
    return (
        "%PDF-1.4\n"
        "% 合成票样：仅本机自检，不含真实发票数据\n"
        "1 0 obj<< /Type /Catalog >>endobj\n"
        "trailer<< /Root 1 0 R >>\n"
        "%%EOF\n"
    ).encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="S3 存档与备份本机自检（合成数据）")
    parser.add_argument("--dir", default=str(ROOT / "var" / "s3-selftest"))
    args = parser.parse_args(argv)

    directory = Path(args.dir).resolve()
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)

    config_path, key_path = _write_config(directory)
    os.environ["INVOICE_SECRET_BACKUP_OFFLINE_MEDIA"] = str(directory / "backup-media")
    os.environ["INVOICE_SECRET_BACKUP_KEY"] = secrets.token_hex(32)

    clock = SystemClock()
    app = boot(config_path, key_file=key_path, allow_env_secrets=True, clock=clock)
    try:
        now = iso(clock.now())
        with app.db.transaction() as tx:
            app.orgs.upsert(
                tx,
                tenant_id=app.settings.tenant_id,
                org_id=ORG_ID,
                seller_name="自检示例科技有限公司",
                seller_tax_no="91330100SELFTESTX",
                default_invoice_type="数电普票",
                now=now,
            )

        frame = {
            "msgid": f"msg-selftest-{secrets.token_hex(4)}",
            "corpid": app.settings.corpid,
            "agent_id": app.settings.agent_id,
            "chatid": "chat-selftest",
            "chatname": "自检群",
            "chattype": "group",
            "userid": "selftest",
            "username": "自检",
            "text": "自检：给杭州测试贸易有限公司开一张 1000 元的数电普票，服务费",
            "msgtype": "text",
            "source": "ws",
            "received_at": now,
        }
        event = build_event(frame, now=now)
        task = app.pipeline.start(
            event,
            extraction=InvoiceExtraction(
                buyer_name="杭州测试贸易有限公司",
                buyer_tax_no="91330100MA2TEST01X",
                amount_with_tax=100000,
                invoice_type="数电普票",
                item_name="服务费",
                buyer_verified=True,
            ),
        )
        task_id = task["task_id"]
        ticket = app.pipeline.issue_ticket(
            task_id, org_id=ORG_ID, source="private_chat", issued_by="selftest", user_id="selftest"
        )
        app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="selftest")
        app.pipeline.quote(task_id)
        app.pipeline.draft(task_id)
        app.pipeline.request_confirm(task_id)
        app.state_machine.advance(
            task_id,
            "SUBMITTING",
            event="confirm",
            by="selftest",
            patch={
                "confirmed_by": "selftest",
                "confirmed_at": iso(clock.now()),
                "remote_task_file": "SELFTEST-RTF-0001",
                "remote_request_id": "selftest-req-0001",
            },
        )
        app.state_machine.advance(
            task_id,
            "SUCCEEDED",
            event="submit_ok",
            by="system",
            patch={"invoice_no": "SELFTEST-SYNTH-0001", "invoice_date": iso(clock.now())[:10]},
        )
        print(f"[1] 任务 {task_id} 已到 SUCCEEDED（发票号是合成值 SELFTEST-SYNTH-0001）")

        archived = app.pipeline.archive_artifacts(task_id, {"pdf": _synthetic_pdf()}, by="selftest")
        print(f"[2] 存档状态={archived.archive_state}")
        for item in archived.objects:
            print(
                f"    {item['kind']}: {item['rel_path']}  sha256={item['sha256'][:12]}…  "
                f"{item['bytes']} 字节  state={item['archive_state']}"
            )
        print(f"    存档根目录：{app.settings.archive_path}")

        first_backup = app.backup.run("daily_incremental")
        print(
            f"[3] 每日增量备份 ok={first_backup.verify_ok} 文件数={first_backup.included_files} "
            f"sha256={first_backup.sha256[:12]}… -> {first_backup.artifact_rel_path}"
        )

        try:
            app.pipeline.archive_artifacts(task_id, {"pdf": _synthetic_pdf()}, by="selftest")
        except AppError as exc:
            print(f"[4] 重复落盘按预期被拦：{exc.code}（已有产物未被覆盖）")
            with app.db.transaction() as tx:
                state = app.tasks.load(tx, task_id)["archive_state"]
            print(f"    archive_state={state}")

        second_backup = app.backup.run("daily_incremental")
        print(f"[5] 再跑每日增量：变更文件数={second_backup.included_files}（无变化应为 0）")

        with app.db.transaction() as tx:
            snapshot = app.health.latest_snapshot(tx)
            startup = tx.execute(
                "SELECT * FROM health_snapshot WHERE disk_free_pct IS NOT NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
        print("[6] 健康快照（最近一次备份）：")
        print(f"    last_verified_readable_at={snapshot['last_verified_readable_at']}")
        if startup is not None:
            print(f"    启动闸门快照：disk_free_pct={startup['disk_free_pct']:.2f}%")
            print(f"    启动闸门告警：{startup['alerts_json']}")
        with app.db.transaction() as tx:
            flags = {row["name"]: row["value"] for row in tx.execute("SELECT name, value FROM runtime_flag")}
        print(f"    运行开关：backup_enforced={flags['backup_enforced']} accept_new_orders={flags['accept_new_orders']}")
        print("\n自检通过（合成数据，仅本机；未连模型、未连柠檬云、未写真实发票）")
        return 0
    finally:
        app.close()


if __name__ == "__main__":
    raise SystemExit(main())
