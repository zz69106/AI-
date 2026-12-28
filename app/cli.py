"""命令行入口：``python -m app.cli <command>``。

骨架阶段只提供"能证明骨架成立"的命令：初始化开发配置、验签、迁移、健康快照、
以及把一条假消息走完主链路骨架（``demo``）。
"""

from __future__ import annotations

import argparse
import copy
import json
import secrets
import sys
import uuid
from pathlib import Path

from app.clock import iso
from app.config.loader import load_config
from app.config.secrets import EnvSecretProvider
from app.config.signature import load_key_file, sign_file
from app.errors import AppError
from app.main import App, boot, describe

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = REPO_ROOT / "config" / "config.example.json"

DEMO_ORGS = (
    ("org-demo-01", "杭州示例科技有限公司", "91330100MA2ABCDE1X"),
    ("org-demo-02", "杭州第二示例有限公司", "91330100MA2ABCDE2Y"),
)

DEMO_MESSAGE = "给杭州测试贸易有限公司（税号 91330100MA2TEST01X）开一张 1000 元的数电普票，服务费"


def _print_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def cmd_init_dev_config(args: argparse.Namespace) -> int:
    directory = Path(args.dir)
    directory.mkdir(parents=True, exist_ok=True)
    document = copy.deepcopy(json.loads(TEMPLATE.read_text(encoding="utf-8")))
    # 开发态：路径相对配置文件目录，避免写到仓库根目录
    document["storage"]["local_runtime"]["path"] = "runtime.db"
    document["storage"]["local_archive"]["path"] = "archive"
    # 开发态把 lemon 的运行目录也收进本目录，避免往仓库外写文件
    document["lemon"]["runtime_dir"] = "lemon/runtime"
    document["lemon"]["workspace_dir"] = "lemon/workspace"
    document["lemon"]["cache_dir"] = "lemon/cache"

    config_path = directory / "dev.config.json"
    config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    key_path = directory / "dev.config.key"
    key_path.write_text(secrets.token_bytes(32).hex() + "\n", encoding="utf-8")
    sign_file(config_path, load_key_file(key_path))
    print(f"已生成：{config_path}")
    print(f"已生成：{key_path}（仅本机使用，勿入库、勿外发）")
    print(f"已生成：{config_path}.sig")
    print()
    print("下一步：")
    print(f"  python -m app.cli demo --config {config_path} --key-file {key_path}")
    return 0


def cmd_sign_config(args: argparse.Namespace) -> int:
    sig = sign_file(args.config, load_key_file(args.key_file))
    print(f"已签名：{sig}")
    return 0


def cmd_check_config(args: argparse.Namespace) -> int:
    loaded = load_config(args.config, key_file=args.key_file, provider=EnvSecretProvider())
    print("配置验签与 config/1 校验通过")
    _print_json(
        {
            "tenant_id": loaded.settings.tenant_id,
            "corpid": loaded.settings.corpid,
            "runtime_db": str(loaded.settings.runtime_db_path),
            "archive": str(loaded.settings.archive_path),
            "confirmers": list(loaded.settings.authorized_confirmer_ids),
            "lemon_mode": loaded.settings.lemon.mode,
            "allow_confirm": loaded.settings.lemon.allow_confirm,
        }
    )
    return 0


def _open_app(args: argparse.Namespace) -> App:
    return boot(
        args.config,
        key_file=args.key_file,
        allow_env_secrets=getattr(args, "allow_env_secrets", False),
    )


def cmd_migrate(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        with app.db.transaction() as tx:
            versions = [row["version"] for row in tx.execute("SELECT version FROM schema_migrations ORDER BY version")]
            tables = [
                row["name"]
                for row in tx.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
                )
            ]
        print(f"迁移已应用：{versions}")
        print(f"表（{len(tables)}）：{', '.join(tables)}")
        return 0
    finally:
        app.close()


def cmd_health(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        _print_json(describe(app))
        return 0
    finally:
        app.close()


def cmd_demo(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        clock = app.clock
        now = iso(clock.now())
        with app.db.transaction() as tx:
            for org_id, name, tax_no in DEMO_ORGS:
                app.orgs.upsert(
                    tx,
                    tenant_id=app.settings.tenant_id,
                    org_id=org_id,
                    seller_name=name,
                    seller_tax_no=tax_no,
                    default_invoice_type="数电普票",
                    now=now,
                )

        frame = {
            "msgid": f"msg-demo-{uuid.uuid4().hex[:8]}",
            "corpid": app.settings.corpid,
            "agent_id": app.settings.agent_id,
            "chatid": "chat-demo-01",
            "chatname": "开票测试群",
            "chattype": "group",
            "userid": "zhangsan",
            "username": "张三",
            "text": args.message,
            "msgtype": "text",
            "source": "ws",
            "received_at": now,
        }
        print(f"[入站] {frame['text']}")
        result = app.gateway.ingest(frame)
        if not result.task_id:
            print(f"[结束] 未建任务：lane={result.lane} duplicate={result.duplicate} code={result.error_code}")
            return 0

        task_id = result.task_id
        print(f"[任务] {task_id} 状态={app.pipeline.state_of(task_id)}")

        ticket = app.pipeline.issue_ticket(
            task_id,
            org_id=args.org,
            source="private_chat",
            issued_by="system",
            user_id="zhangsan",
            chat_id_at_issue=frame["chatid"],
        )
        print(f"[点选] 凭证 {ticket['ticket_id'][:12]}… 主体 {args.org}（凭证明文不出群、不进模型）")

        try:
            task = app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
            print(f"[兑换] 状态={task['state']} 销方={task['seller_name']} 锁键={task['lock_key'][:12]}…")
            task = app.pipeline.quote(task_id)
            print(f"[试算] 状态={task['state']} quote_id={task['quote_id']}")

            task = app.pipeline.draft(task_id)
            print(f"[草稿] 状态={task['state']} draft_ref={task['draft_ref']}")

            task, reply = app.pipeline.request_confirm(task_id)
            print(f"[待确认] 状态={task['state']}")
            print(f"[回复] {reply.text}")

            if args.confirm:
                # 群内确认路由：第一句只上膛，第二句才提交（默认 allow_confirm=false → 会被闸门拦住）
                for index in (1, 2):
                    confirm_frame = dict(frame, msgid=f"msg-demo-confirm-{index}", text="确认开票")
                    print(f"[确认{index}] 群里发送「确认开票」")
                    app.gateway.ingest(confirm_frame)
                print(f"[确认后状态] {app.pipeline.state_of(task_id)}")
        except AppError as exc:
            # 例如重复执行 demo：同主体同额命中 5 分钟防重复锁（INV-3001），这是预期行为
            print(f"[拦截] {exc.code}：{exc.message}")
            print("提示：换主体用 --org org-demo-02，或删除 var/runtime.db 重新演示。")
            return 0

        with app.db.transaction() as tx:
            transitions = app.tasks.transitions(tx, task_id)
            audits = app.ledger.audit_trail(tx, task_id)
            ledger = app.ledger.by_event(tx, frame["msgid"])
        print("\n[状态迁移]")
        for row in transitions:
            print(f"  {row['seq']}. {row['from_state'] or '—'} → {row['to_state']}"
                  f"  event={row['event']} by={row['by']} applied={row['applied']}")
        print("\n[审计]")
        for row in audits:
            print(f"  {row['action']} {row['outcome']} {row['error_code'] or ''}".rstrip())
        print("\n[入站台账]")
        _print_json(
            {
                "event_id": ledger["event_id"],
                "lane": ledger["lane"],
                "decision": ledger["decision"],
                "task_id": ledger["task_id"],
                "reply_state": ledger["reply_state"],
            }
        )
        print("\n[任务终态快照（节选）]")
        _print_json(
            {
                "task_id": task["task_id"],
                "state": task["state"],
                "org_id": task["org_id"],
                "org_source": task["org_source"],
                "seller_name": task["seller_name"],
                "amount_with_tax": task["amount_with_tax"],
                "lock_key": task["lock_key"],
                "archive_state": task["archive_state"],
                "terminal_at": task["terminal_at"],
            }
        )
        print("\n说明：本命令只走到 AWAIT_CONFIRM，不自动确认、不伪造 SUCCEEDED（§2.9.5 防编造）。")
        return 0
    finally:
        app.close()


def cmd_show_task(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        task = app.pipeline.task(args.task_id)
        with app.db.transaction() as tx:
            transitions = app.tasks.transitions(tx, args.task_id)
            audits = app.ledger.audit_trail(tx, args.task_id)
        _print_json({"task": task, "transitions": transitions, "audit": audits})
        return 0
    finally:
        app.close()


def cmd_draft(args: argparse.Namespace) -> int:
    """生成草稿（预览 + 柠檬云任务文件）。mode=stub 时走桩，不碰柠檬云。"""
    app = _open_app(args)
    try:
        task = app.pipeline.draft(args.task_id)
        print(f"[草稿] 状态={task['state']}｜draft_ref={task.get('draft_ref') or '—'}")
        result = task.get("draft_result") or {}
        print(
            f"[草稿摘要] outcome={result.get('outcome')}｜校验通过={result.get('validation_passed')}"
            f"｜任务文件={result.get('task_file') or '（桩模式无任务文件）'}"
        )
        if result.get("validation_errors"):
            print(f"[校验问题] {'；'.join(str(item) for item in result['validation_errors'][:5])}")
        return 0
    finally:
        app.close()


def cmd_confirm(args: argparse.Namespace) -> int:
    """真提交开票（唯一不可逆动作）。三道闸门在 pipeline.confirm_invoice 内。"""
    app = _open_app(args)
    try:
        task, reply = app.pipeline.confirm_invoice(
            args.task_id,
            confirmer=args.confirmer,
            confirmation=args.confirm_token,
            retry=args.retry,
        )
        print(f"[提交结果] 状态={task['state']}｜尝试={task.get('attempt')}")
        print(f"[发票] 号={task.get('invoice_no') or '—'}｜日期={task.get('invoice_date') or '—'}")
        print(f"[存档] pdf={task.get('pdf_path') or '—'}｜ofd={task.get('ofd_path') or '—'}")
        print(f"[回复] {reply.text}")
        _print_json({"submitted_at": task.get("submitted_at"), "submit_result": task.get("submit_result")})
        return 0
    finally:
        app.close()


def cmd_mark_unknown(args: argparse.Namespace) -> int:
    """把提交中卡死的任务手工转入 UNKNOWN（不自动重试）。"""
    app = _open_app(args)
    try:
        task = app.pipeline.mark_unknown(args.task_id, by=args.by, reason=args.reason)
        print(f"[状态] {task['state']}（已转入待人工核对，禁止再次提交）")
        return 0
    finally:
        app.close()


def cmd_reconcile(args: argparse.Namespace) -> int:
    """UNKNOWN 人工对账落定（不允许自动重试；必须给证据）。"""
    app = _open_app(args)
    try:
        task = app.pipeline.resolve_unknown(
            args.task_id,
            conclusion=args.conclusion,
            by=args.by,
            evidence=args.evidence,
            invoice_no=args.invoice_no or "",
            invoice_date=args.invoice_date or "",
            pdf_path=args.pdf_path or "",
            ofd_path=args.ofd_path or "",
        )
        print(f"[对账] 状态={task['state']}｜结论={args.conclusion}｜证据={args.evidence}")
        print(f"[发票] 号={task.get('invoice_no') or '—'}｜日期={task.get('invoice_date') or '—'}")
        return 0
    finally:
        app.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app", description="AI 自动开票系统 · 骨架 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-dev-config", help="生成开发用配置 + 签名密钥（仅本机）")
    p.add_argument("--dir", default="var")
    p.set_defaults(func=cmd_init_dev_config)

    p = sub.add_parser("sign-config", help="给配置签名（机构机器上用签名密钥）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file", required=True)
    p.set_defaults(func=cmd_sign_config)

    p = sub.add_parser("check-config", help="验签 + config/1 校验（不碰数据库）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.set_defaults(func=cmd_check_config)

    for name, func, help_text in (
        ("migrate", cmd_migrate, "应用迁移并列出表"),
        ("health", cmd_health, "打印启动闸门与健康快照"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", required=True)
        p.add_argument("--key-file")
        p.set_defaults(func=func)

    p = sub.add_parser("demo", help="把一条假消息走完主链路骨架（到 AWAIT_CONFIRM）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--message", default=DEMO_MESSAGE)
    p.add_argument("--org", default=DEMO_ORGS[0][0])
    p.add_argument(
        "--confirm",
        action="store_true",
        help="走一遍群内确认路由（第一句上膛、第二句提交；allow_confirm=false 时会被闸门拦住）",
    )
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("show-task", help="查看任务、迁移与审计")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", required=True)
    p.set_defaults(func=cmd_show_task)

    p = sub.add_parser("draft", help="生成草稿（预览 + 柠檬云任务文件；stub 模式不碰柠檬云）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", required=True)
    p.set_defaults(func=cmd_draft)

    p = sub.add_parser("confirm", help="真提交开票（需 lemon.allow_confirm=true，且人工给出口令）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", required=True)
    p.add_argument("--confirmer", required=True, help="授权确认人 user_id（必须在 invoice.authorized_confirmer_ids）")
    p.add_argument("--confirm-token", required=True, help="明确确认口令：确认开票")
    p.add_argument("--retry", action="store_true", help="仅对 FAILED_RETRYABLE / WAIT_AUTH 的人工重试")
    p.set_defaults(func=cmd_confirm)

    p = sub.add_parser("mark-unknown", help="提交中卡死 → 手工转 UNKNOWN（之后再 reconcile）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", required=True)
    p.add_argument("--by", required=True, help="操作人 user_id")
    p.add_argument("--reason", required=True, help="卡死原因（进程崩溃 / 断电 / CLI 无回执）")
    p.set_defaults(func=cmd_mark_unknown)

    p = sub.add_parser("reconcile", help="UNKNOWN 人工对账落定（必须给证据，禁止自动重试）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", required=True)
    p.add_argument("--by", required=True, help="对账人 user_id")
    p.add_argument("--evidence", required=True, help="证据引用：税局查询截图号 / CLI 回执编号")
    p.add_argument("--conclusion", required=True, choices=["SUCCEEDED", "FAILED_FINAL"])
    p.add_argument("--invoice-no")
    p.add_argument("--invoice-date")
    p.add_argument("--pdf-path")
    p.add_argument("--ofd-path")
    p.set_defaults(func=cmd_reconcile)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except AppError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
