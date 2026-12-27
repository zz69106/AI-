"""命令行入口：``python -m app.cli <command>``。

骨架阶段只提供"能证明骨架成立"的命令：初始化开发配置、验签、迁移、健康快照、
以及把一条假消息走完主链路骨架（``demo``）。
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import secrets
import sys
import uuid
from pathlib import Path

from app.adapters.lemon_cli import error_policy_table
from app.clock import iso
from app.config.loader import load_config
from app.config.secrets import EnvSecretProvider
from app.config.signature import load_key_file, sign_file
from app.errors import AppError
from app.gateway.wecom_ingress import WeComAibotIngress
from app.gateway.wecom_reply import AibotReplySink
from app.main import App, boot, describe
from app.ops.restore import reconcile_after_restore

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
            "model_provider": loaded.settings.model_provider,
            "model_endpoint": loaded.settings.model_endpoint,
            "model_name": loaded.settings.model_name,
            "model_api_key_ref": loaded.settings.model_api_key_ref,
            "lemon_mode": loaded.settings.lemon_mode,
            "lemon_launcher_path": loaded.settings.lemon_launcher_path,
            "lemon_runtime_dir": loaded.settings.lemon_runtime_dir,
            "lemon_workspace_dir": loaded.settings.lemon_workspace_dir,
            "lemon_cache_dir": loaded.settings.lemon_cache_dir,
            "lemon_api_key_ref": loaded.settings.lemon_api_key_ref,
            "lemon_allow_confirm": loaded.settings.lemon_allow_confirm,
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


def cmd_lemon_health(args: argparse.Namespace) -> int:
    """只读工具的装配自检：不调用柠檬云，只看配置、路径与开关是否就绪。"""
    app = _open_app(args)
    try:
        health = dict(app.invoice_tools.health())
        payload = {
            "lemon_mode": app.settings.lemon_mode,
            "confirm_enabled": app.settings.lemon_allow_confirm,
            "tools_health": health,
        }
        if app.settings.lemon_mode == "real":
            payload["error_policy"] = error_policy_table()
        _print_json(payload)
        return 0 if health.get("ok") else 1
    finally:
        app.close()


def cmd_lemon_tool(args: argparse.Namespace) -> int:
    """本机联调入口：手动跑一次只读工具（search_customer / get_customer / quote_invoice）。

    这条路不经过模型，用来单独验证"配置切到 real 后，柠檬云 CLI 是否真的能查回客户"。
    """
    try:
        arguments = json.loads(args.args) if args.args else {}
    except json.JSONDecodeError as exc:
        print(f"失败：--args 不是合法 JSON：{exc}", file=sys.stderr)
        return 2
    if not isinstance(arguments, dict):
        print("失败：--args 必须是 JSON 对象", file=sys.stderr)
        return 2

    app = _open_app(args)
    try:
        result = app.invoice_tools.call(args.name, arguments)
        _print_json(
            {
                "tool": args.name,
                "lemon_mode": app.settings.lemon_mode,
                "ok": result.ok,
                "payload": dict(result.payload),
            }
        )
        return 0 if result.ok else 1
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
        print(
            f"真提交：已禁用（lemon.mode={app.settings.lemon_mode}，"
            f"lemon.allow_confirm={app.settings.lemon_allow_confirm}）——本命令不会提交真发票。"
        )
        return 0
    finally:
        app.close()


def cmd_serve_wecom(args: argparse.Namespace) -> int:
    """启动真实企微智能机器人长连接（S1 真入口）。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    sink = AibotReplySink()
    app = boot(
        args.config,
        key_file=args.key_file,
        allow_env_secrets=args.allow_env_secrets,
        sink=sink,
    )
    try:
        ingress = WeComAibotIngress(
            gateway=app.gateway,
            sink=sink,
            settings=app.settings,
            provider=app.secrets,
            clock=app.clock,
            lock_path=args.lock_file,
        )
        ingress.run()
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
            objects = app.archive_repo.objects(tx, args.task_id)
        _print_json(
            {"task": task, "transitions": transitions, "audit": audits, "archive_objects": objects}
        )
        return 0
    finally:
        app.close()


def _read_artifact(path: str | None) -> bytes | None:
    if not path:
        return None
    return Path(path).read_bytes()


def cmd_archive_task(args: argparse.Namespace) -> int:
    """把已经开票成功（SUCCEEDED）任务的产物落到本机归档目录。"""
    app = _open_app(args)
    try:
        artifacts = {
            kind: data
            for kind, data in (
                ("pdf", _read_artifact(args.pdf)),
                ("ofd", _read_artifact(args.ofd)),
                ("xml", _read_artifact(args.xml)),
            )
            if data is not None
        }
        if not artifacts:
            print("失败：至少给一个 --pdf / --ofd / --xml", file=sys.stderr)
            return 2
        result = app.pipeline.archive_artifacts(args.task_id, artifacts, by=args.by)
        _print_json(
            {
                "task_id": result.task_id,
                "archive_state": result.archive_state,
                "root": str(result.root),
                "objects": [dict(item) for item in result.objects],
            }
        )
        return 0
    finally:
        app.close()


def cmd_backup(args: argparse.Namespace) -> int:
    """跑一次备份（daily → 增量；full → 周全量），并回显校验结果与健康快照。"""
    app = _open_app(args)
    try:
        kind = "daily_incremental" if args.kind == "daily" else "weekly_full"
        if args.target_dir:
            app.backup.use_target_dir(args.target_dir)      # 仅本机验证用
        result = app.backup.run(kind)
        with app.db.transaction() as tx:
            snapshot = app.health.latest_snapshot(tx)
        _print_json({"backup": result.as_dict(), "health_snapshot": snapshot})
        return 0
    finally:
        app.close()


def cmd_reconcile_after_restore(args: argparse.Namespace) -> int:
    """恢复后对账入口（S3 桩）：明确报未实现，不假装对过账。"""
    app = _open_app(args)
    try:
        payload = reconcile_after_restore(
            db=app.db,
            health=app.health,
            clock=app.clock,
            task_ids=args.task_id or None,
        )
        _print_json(payload)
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

    p = sub.add_parser("demo", help="把一条消息走完主链路（模型 → 建单 → 到 AWAIT_CONFIRM）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--message", default=DEMO_MESSAGE)
    p.add_argument("--org", default=DEMO_ORGS[0][0])
    p.add_argument(
        "--allow-env-secrets",
        action="store_true",
        help="开发态允许用环境变量解析 *_ref（生产不要加）",
    )
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("show-task", help="查看任务、迁移、审计与存档索引")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", required=True)
    p.set_defaults(func=cmd_show_task)

    p = sub.add_parser("archive-task", help="把 SUCCEEDED 任务的 PDF/OFD/XML 落到本地归档目录")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", required=True)
    p.add_argument("--pdf")
    p.add_argument("--ofd")
    p.add_argument("--xml")
    p.add_argument("--by", default="ops", help="操作者（审计留痕）")
    p.add_argument("--allow-env-secrets", action="store_true")
    p.set_defaults(func=cmd_archive_task)

    p = sub.add_parser("backup", help="跑一次备份：daily=每日增量 / full=每周全量")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--kind", choices=("daily", "full"), default="daily")
    p.add_argument("--target-dir", default=None, help="仅本机验证：临时指定备份介质目录")
    p.add_argument(
        "--allow-env-secrets",
        action="store_true",
        help="开发态允许用环境变量解析 *_ref（备份密钥/介质；生产不要加）",
    )
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("reconcile-after-restore", help="恢复后对账入口（S3 桩，未实现）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--task-id", action="append", default=None)
    p.set_defaults(func=cmd_reconcile_after_restore)

    p = sub.add_parser("lemon-health", help="只读工具装配自检（不调用柠檬云）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--allow-env-secrets", action="store_true")
    p.set_defaults(func=cmd_lemon_health)

    p = sub.add_parser("lemon-tool", help="手动跑一次只读工具（search_customer / get_customer / quote_invoice）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument(
        "--name",
        required=True,
        choices=("search_customer", "get_customer", "quote_invoice"),
    )
    p.add_argument("--args", default="{}", help='JSON 参数，例如 \'{"query":"示例公司"}\'')
    p.add_argument(
        "--allow-env-secrets",
        action="store_true",
        help="开发态允许用环境变量解析 *_ref（柠檬云 API Key 也从这里来）",
    )
    p.set_defaults(func=cmd_lemon_tool)

    p = sub.add_parser("serve-wecom", help="启动企微智能机器人长连接（S1 真入口）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument(
        "--allow-env-secrets",
        action="store_true",
        help="开发态允许用环境变量解析 *_ref（生产不要加）",
    )
    p.add_argument("--lock-file", default=None, help="单实例锁文件，默认在运行库同目录")
    p.set_defaults(func=cmd_serve_wecom)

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
