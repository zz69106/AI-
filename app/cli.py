"""命令行入口：``python -m app.cli <command>``。

骨架阶段只提供"能证明骨架成立"的命令：初始化开发配置、验签、迁移、健康快照、
以及把一条假消息走完主链路骨架（``demo``）。
"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import secrets
import sys
import unicodedata
import uuid
from pathlib import Path

from app.adapters.lemon_cli import error_policy_table
from app.clock import iso
from app.config.loader import load_config
from app.config.secrets import resolve_provider
from app.config.signature import load_key_file, sign_file
from app.console import DEFAULT_HOST, DEFAULT_PORT, ConsoleServer
from app.console.startup import (
    DEFAULT_TOKEN_FILE,
    open_dashboard,
    token_is_stale,
    write_token_file,
)
from app.errors import AppError
from app.gateway.file_delivery import FileDeliveryService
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
    provider = resolve_provider(allow_env=getattr(args, "allow_env_secrets", False))
    loaded = load_config(args.config, key_file=args.key_file, provider=provider)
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


# --- 主体清单与授权（S6：没有管理页也能把一家新企业接进来）---------------------
#
# 三条入口：org-list / org-add / org-disable 管"能开给哪几家"，
# grant-list / grant-add / grant-revoke 管"谁能选哪家"。
# 主体是运行数据，不是配置——所以这些命令只动运行库，不写 config。


def _display_width(text: str) -> int:
    """终端列宽（中文算 2 列），只为对齐好看，不参与任何判定。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(text))


def _pad(text: str, width: int) -> str:
    text = str(text)
    return text + " " * max(width - _display_width(text), 0)


def _print_table(headers: tuple[str, ...], rows: list[tuple]) -> None:
    widths = [_display_width(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], _display_width(cell))
    print("  ".join(_pad(header, widths[i]) for i, header in enumerate(headers)).rstrip())
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(_pad(cell, widths[i]) for i, cell in enumerate(row)).rstrip())


def cmd_org_list(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        with app.db.transaction() as tx:
            tenant_id = app.settings.tenant_id
            rows = app.orgs.list(tx, tenant_id, include_inactive=args.include_inactive)
            grants_on = app.orgs.grants_configured(tx, tenant_id)
        if not rows:
            print("主体清单为空：先用 org-add --name --tax-no 添加第一家主体。")
            return 0
        _print_table(
            ("org_id", "名称", "税号", "状态", "默认票种"),
            [
                (
                    row["org_id"],
                    row["seller_name"],
                    row["seller_tax_no"],
                    row["status"],
                    row["default_invoice_type"] or "—",
                )
                for row in rows
            ],
        )
        print()
        print(f"共 {len(rows)} 家；停用主体不会被选为开票主体，历史任务照常可查。")
        print(
            "按人授权：已启用（只有有效授权的人员能选）"
            if grants_on
            else "按人授权：未启用（本机构 active 主体都可选；执行过一次 grant-add 后自动进入严格模式）"
        )
        return 0
    finally:
        app.close()


def cmd_org_add(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            row = app.orgs.add(
                tx,
                tenant_id=app.settings.tenant_id,
                seller_name=args.name,
                seller_tax_no=args.tax_no,
                default_invoice_type=args.default_invoice_type,
                now=now,
            )
            app.ledger.audit(
                tx,
                at=now,
                actor=args.by,
                action="org.add",
                outcome="ok",
                lane="system",
                object_type="org_catalog",
                object_id=row["org_id"],
                detail={"status": row["status"], "reactivated": row["reactivated"]},
            )
        action = "已重新启用" if row["reactivated"] else "已新增"
        print(f"{action}：{row['org_id']}　{row['seller_name']}")
        print(f"状态：active　默认票种：{row['default_invoice_type'] or '—'}")
        print("org_id 写入后不可变（换主体只能整单作废重开），后续请一直引用这个号。")
        return 0
    finally:
        app.close()


def cmd_org_disable(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            row = app.orgs.disable(tx, tenant_id=app.settings.tenant_id, org_id=args.org_id, now=now)
            app.ledger.audit(
                tx,
                at=now,
                actor=args.by,
                action="org.disable",
                outcome="ok",
                lane="system",
                object_type="org_catalog",
                object_id=row["org_id"],
                detail={"changed": row["changed"], "status": row["status"]},
            )
        if row["changed"]:
            print(f"已停用：{row['org_id']}　{row['seller_name']}")
            print("停用是逻辑下线，不删数据：已开出的任务仍能显示主体名称与税号。")
        else:
            print(f"已是停用状态：{row['org_id']}　{row['seller_name']}（本次未改动）")
        return 0
    finally:
        app.close()


def cmd_grant_list(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        with app.db.transaction() as tx:
            tenant_id = app.settings.tenant_id
            rows = app.orgs.grant_list(
                tx, tenant_id, user_id=args.user_id, include_revoked=args.include_revoked
            )
            grants_on = app.orgs.grants_configured(tx, tenant_id)
        if not rows:
            print("没有匹配的授权记录：用 grant-add --user-id --org-id 授权别人选主体。")
            print(
                "按人授权：已启用（历史授权记录仍在，未出现在上表的人员不能选）"
                if grants_on
                else "按人授权：未启用（本机构 active 主体都可选）。"
            )
            return 0
        _print_table(
            ("user_id", "org_id", "主体名称", "主体状态", "授权人", "授权时间", "撤销时间"),
            [
                (
                    row["user_id"],
                    row["org_id"],
                    row["seller_name"] or "（主体已不在清单）",
                    row["org_status"] or "—",
                    row["granted_by"],
                    row["granted_at"],
                    row["revoked_at"] or "—",
                )
                for row in rows
            ],
        )
        print()
        print("按人授权：已启用，未出现在上表（或已撤销）的人员不能选中该主体。" if grants_on else "按人授权：未启用。")
        return 0
    finally:
        app.close()


def cmd_grant_add(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            result = app.orgs.grant_add(
                tx,
                tenant_id=app.settings.tenant_id,
                user_id=args.user_id,
                org_id=args.org_id,
                granted_by=args.by,
                now=now,
            )
            app.ledger.audit(
                tx,
                at=now,
                actor=args.by,
                action="grant.add",
                outcome="ok",
                lane="system",
                object_type="staff_org_grant",
                object_id=f"{result['user_id']}@{result['org_id']}",
                detail={"created": result["created"]},
            )
        if result["created"]:
            print(f"已授权：{result['user_id']} → {result['org_id']}（授权人 {result['granted_by']}）")
            print("此后本机构进入按人授权模式：没有有效授权的人员不能选中该主体。")
        else:
            print(f"已存在有效授权：{result['user_id']} → {result['org_id']}（重复授权幂等，未新增行）")
        return 0
    finally:
        app.close()


def cmd_grant_revoke(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            result = app.orgs.grant_revoke(
                tx,
                tenant_id=app.settings.tenant_id,
                user_id=args.user_id,
                org_id=args.org_id,
                revoked_by=args.by,
                now=now,
            )
            app.ledger.audit(
                tx,
                at=now,
                actor=args.by,
                action="grant.revoke",
                outcome="ok",
                lane="system",
                object_type="staff_org_grant",
                object_id=f"{result['user_id']}@{result['org_id']}",
                detail={"revoked_at": result["revoked_at"]},
            )
        print(f"已撤销：{result['user_id']} → {result['org_id']}，即刻不能再选中该主体。")
        return 0
    finally:
        app.close()


def _binding_target(args: argparse.Namespace) -> tuple[str | None, str | None]:
    """把 CLI 参数归一成 (chat_id, user_id)，并做互斥校验。"""
    chat_type = args.chat_type
    if chat_type == "group":
        if not str(args.chat_id or "").strip():
            raise AppError("CHAT_BIND_CHAT_ID_REQUIRED", "群聊绑定必须给 --chat-id", exit_code=2)
        if str(args.user_id or "").strip():
            raise AppError(
                "CHAT_BIND_TARGET_CONFLICT", "群聊绑定按 chat_id，不能同时给 --user-id", exit_code=2
            )
        return str(args.chat_id).strip(), None
    if not str(args.user_id or "").strip():
        raise AppError("CHAT_BIND_USER_REQUIRED", "单聊绑定必须给 --user-id", exit_code=2)
    if str(args.chat_id or "").strip():
        raise AppError(
            "CHAT_BIND_TARGET_CONFLICT", "单聊绑定按 user_id，不能同时给 --chat-id", exit_code=2
        )
    return None, str(args.user_id).strip()


def cmd_bind_list(args: argparse.Namespace) -> int:
    app = _open_app(args)
    try:
        with app.db.transaction() as tx:
            rows = app.bindings.list(
                tx,
                app.settings.tenant_id,
                chat_type=args.chat_type,
                chat_id=args.chat_id,
                user_id=args.user_id,
                include_disabled=args.include_disabled,
            )
        if not rows:
            print("没有匹配的会话主体绑定：用 bind-add 绑定群或单聊。")
            return 0
        _print_table(
            ("类型", "会话/用户", "org_id", "主体", "范围", "默认", "状态", "创建人", "更新时间"),
            [
                (
                    "群聊" if row["chat_type"] == "group" else "单聊",
                    row["chat_id"] or row["user_id"],
                    row["org_id"] or "—",
                    (
                        "全部 active 主体（scope=all）"
                        if row["scope"] == "all"
                        else (row["seller_name"] or "（主体已不在清单）")
                    ),
                    row["scope"],
                    "是" if row["is_default"] else "—",
                    row["status"],
                    row["created_by"],
                    row["updated_at"],
                )
                for row in rows
            ],
        )
        print()
        print("绑定只是会话范围，不是授权：最终可用主体仍要与用户授权求交集。")
        return 0
    finally:
        app.close()


def cmd_bind_add(args: argparse.Namespace) -> int:
    chat_id, user_id = _binding_target(args)
    org_ids = list(args.org_id or [])
    if args.all and org_ids:
        raise AppError("CHAT_BIND_TARGET_CONFLICT", "不能同时指定 --org-id 与 --all", exit_code=2)
    if not args.all and not org_ids:
        raise AppError("CHAT_BIND_ORG_REQUIRED", "请给 --org-id，或用 --all 做全绑定", exit_code=2)
    if args.all:
        if args.chat_type != "group":
            raise AppError("CHAT_BIND_ALL_ONLY_GROUP", "scope=all 只允许群聊", exit_code=2)
        if not args.confirm_internal_admin_group:
            raise AppError(
                "CHAT_BIND_ALL_REQUIRES_ADMIN_CONFIRM",
                "scope=all 只用于内部管理群；确认时加 --confirm-internal-admin-group",
                exit_code=2,
            )
    if args.default and (args.chat_type != "single" or len(org_ids) != 1):
        raise AppError(
            "CHAT_BIND_DEFAULT_ONLY_SINGLE",
            "--default 只允许单聊且一次只绑定一个主体",
            exit_code=2,
        )

    app = _open_app(args)
    try:
        now = iso(app.clock.now())
        tenant_id = app.settings.tenant_id
        if args.all:
            with app.db.transaction() as tx:
                row = app.bindings.add_all(
                    tx, tenant_id=tenant_id, chat_id=chat_id or "", created_by=args.by, now=now
                )
                app.ledger.audit(
                    tx,
                    at=now,
                    actor=args.by,
                    action="chat_bind.add_all",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=f"group:{chat_id}",
                    detail={"scope": "all", "changed": row["changed"]},
                )
            if row["changed"]:
                print(f"已设置全绑定（scope=all）：{chat_id}")
                print("全绑定只用于内部管理群；它不收窄候选，但仍要与用户授权求交集。")
            else:
                print(f"已存在全绑定（scope=all）：{chat_id}（未改动）")
            return 0

        for org_id in org_ids:
            with app.db.transaction() as tx:
                org = app.orgs.get_any(tx, tenant_id, org_id)
                if org is None:
                    raise AppError("ORG_NOT_FOUND", f"主体不存在：{org_id}")
                if org["status"] != "active":
                    raise AppError("ORG_INACTIVE", f"主体 {org_id} 已停用，不能绑定")
                row = app.bindings.add_org(
                    tx,
                    tenant_id=tenant_id,
                    chat_type=args.chat_type,
                    chat_id=chat_id,
                    user_id=user_id,
                    org_id=org_id,
                    is_default=bool(args.default),
                    created_by=args.by,
                    now=now,
                )
                app.ledger.audit(
                    tx,
                    at=now,
                    actor=args.by,
                    action="chat_bind.add",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=f"{args.chat_type}:{chat_id or user_id}:{org_id}",
                    detail={
                        "changed": row["changed"],
                        "reactivated": row["reactivated"],
                        "default": bool(row.get("is_default")),
                    },
                )
            if row["changed"]:
                action = "已重新启用" if row["reactivated"] else "已绑定"
                suffix = "（默认）" if row.get("is_default") else ""
                print(f"{action}：{chat_id or user_id} → {org_id}{suffix}")
            else:
                print(f"已存在：{chat_id or user_id} → {org_id}（未改动）")
        return 0
    finally:
        app.close()


def cmd_bind_remove(args: argparse.Namespace) -> int:
    chat_id, user_id = _binding_target(args)
    org_ids = list(args.org_id or [])
    if args.all and org_ids:
        raise AppError("CHAT_BIND_TARGET_CONFLICT", "不能同时指定 --org-id 与 --all", exit_code=2)
    if not args.all and not org_ids:
        raise AppError("CHAT_BIND_ORG_REQUIRED", "请给 --org-id，或用 --all 移除全绑定", exit_code=2)
    if args.all and args.chat_type != "group":
        raise AppError("CHAT_BIND_ALL_ONLY_GROUP", "scope=all 只允许群聊", exit_code=2)

    app = _open_app(args)
    try:
        now = iso(app.clock.now())
        tenant_id = app.settings.tenant_id
        if args.all:
            with app.db.transaction() as tx:
                row = app.bindings.remove_all(
                    tx, tenant_id=tenant_id, chat_id=chat_id or "", removed_by=args.by, now=now
                )
                app.ledger.audit(
                    tx,
                    at=now,
                    actor=args.by,
                    action="chat_bind.remove_all",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=f"group:{chat_id}",
                    detail={"scope": "all"},
                )
            print(f"已移除全绑定（scope=all）：{chat_id}（逻辑停用，历史留痕保留）")
            _ = row
            return 0

        for org_id in org_ids:
            with app.db.transaction() as tx:
                app.bindings.remove_org(
                    tx,
                    tenant_id=tenant_id,
                    chat_type=args.chat_type,
                    chat_id=chat_id,
                    user_id=user_id,
                    org_id=org_id,
                    removed_by=args.by,
                    now=now,
                )
                app.ledger.audit(
                    tx,
                    at=now,
                    actor=args.by,
                    action="chat_bind.remove",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=f"{args.chat_type}:{chat_id or user_id}:{org_id}",
                    detail={"status": "disabled"},
                )
            print(f"已移除：{chat_id or user_id} → {org_id}（逻辑停用，历史留痕保留）")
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
                app.bindings.add_org(
                    tx,
                    tenant_id=app.settings.tenant_id,
                    chat_type="group",
                    chat_id="chat-demo-01",
                    org_id=org_id,
                    created_by="demo",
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
        print(f"[投递] {_delivery_note(task)}")
        print(
            f"真提交：已禁用（lemon.mode={app.settings.lemon_mode}，"
            f"lemon.allow_confirm={app.settings.lemon_allow_confirm}）——本命令不会提交真发票。"
        )
        return 0
    finally:
        app.close()


def _delivery_note(task: dict) -> str:
    """演示里把「文件回传」这一段也走一遍判断，但不造假票。"""
    if task["state"] != "SUCCEEDED":
        return (
            f"不投递：任务状态={task['state']}（只有 confirm 返回 SUCCEEDED 才回传 PDF；"
            f"当前 archive_state={task['archive_state']}）→ 群里只会收到文本回复"
        )
    if not task.get("pdf_path"):
        return "不投递：SUCCEEDED 但没有落地 PDF（契约禁止写空 pdf_sha256，等补录后再发）"
    if task["archive_state"] != "ARCHIVED":
        return f"待归档：先落档（archive_state={task['archive_state']}）再同帧回传 PDF"
    return f"投递：同帧被动回复 {task['pdf_path']}（失败只写 pending_notify + 审计，不改开票结果）"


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
        delivery = FileDeliveryService(
            db=app.db,
            tasks=app.tasks,
            cache=app.media_cache,
            notify=app.notify,
            ledger=app.ledger,
            clock=app.clock,
            sink=sink,
            archive_root=app.settings.archive_path,
        )
        ingress = WeComAibotIngress(
            gateway=app.gateway,
            sink=sink,
            settings=app.settings,
            provider=app.secrets,
            clock=app.clock,
            lock_path=args.lock_file,
            delivery=delivery,
        )
        ingress.run()
        return 0
    finally:
        app.close()


def cmd_serve_console(args: argparse.Namespace) -> int:
    """启动本机看板（独立进程，只绑回环，口令换 cookie）。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    loaded = load_config(args.config, key_file=args.key_file)
    server = ConsoleServer(settings=loaded.settings)
    try:
        server.bind(args.host, args.port)
    except AppError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return exc.exit_code

    token_path = Path(args.token_file or DEFAULT_TOKEN_FILE)
    stale = token_is_stale(token_path)
    try:
        write_token_file(token_path, server.token.value, pid=os.getpid())
    except OSError as exc:
        print(f"警告：口令写入 {token_path} 失败：{exc}；请直接使用下方口令。", file=sys.stderr)

    print()
    print(f"看板地址：{server.base_url}/")
    print(f"一次性口令：{server.token.value}")
    if stale:
        print("已更新口令：上次看板进程已不在，旧口令已作废。")
    print(f"口令已同时写入：{token_path}（覆盖写；仅本机可读）")
    print("口令只在本进程本次启动内有效；浏览器用口令换 HttpOnly + SameSite=Strict cookie。")
    print("提示：不要在此窗口按 Ctrl+C 复制文字，用鼠标选中后点右键复制。")
    print("      Ctrl+C 会中断看板进程，浏览器随后会报 “Failed to fetch”。")
    print("      要停止看板请直接关闭本窗口；日志不记录口令与 cookie。")
    print()
    sys.stdout.flush()

    if args.open_browser:
        if not open_dashboard(f"{server.base_url}/"):
            print("未能自动打开浏览器，请手动访问上面的看板地址。")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止看板。")
    return 0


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
    p.add_argument(
        "--allow-env-secrets",
        action="store_true",
        help="开发联调用：从环境变量取签名密钥（生产走本机凭据库）",
    )
    p.set_defaults(func=cmd_check_config)

    for name, func, help_text in (
        ("migrate", cmd_migrate, "应用迁移并列出表"),
        ("health", cmd_health, "打印启动闸门与健康快照"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--config", required=True)
        p.add_argument("--key-file")
        p.set_defaults(func=func)

    p = sub.add_parser("org-list", help="列开票主体（org_id / 名称 / 税号 / 状态 / 默认票种）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument(
        "--include-inactive",
        action="store_true",
        help="连已停用的主体一起列出（默认只看 active）",
    )
    p.set_defaults(func=cmd_org_list)

    p = sub.add_parser("org-add", help="新增开票主体（税号过 GB 32100 校验位，重复税号拒绝）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--name", required=True, help="销方全称（与营业执照一致）")
    p.add_argument("--tax-no", required=True, help="统一社会信用代码（18 位）")
    p.add_argument(
        "--default-invoice-type",
        default=None,
        choices=("数电普票", "数电专票"),
        help="默认票种；不填则在开票时按用户指令走",
    )
    p.add_argument("--by", default="ops", help="操作者（审计留痕）")
    p.set_defaults(func=cmd_org_add)

    p = sub.add_parser("org-disable", help="停用开票主体（逻辑下线，不物理删除）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--org-id", required=True)
    p.add_argument("--by", default="ops", help="操作者（审计留痕）")
    p.set_defaults(func=cmd_org_disable)

    p = sub.add_parser("grant-list", help="列按人授权（staff_org_grant）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--user-id", default=None, help="只看某个人的授权")
    p.add_argument(
        "--include-revoked", action="store_true", help="连已撤销的授权一起列出（默认只看有效）"
    )
    p.set_defaults(func=cmd_grant_list)

    p = sub.add_parser("grant-add", help="给某人授权某个主体（重复授权幂等）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--user-id", required=True, help="企微 userid")
    p.add_argument("--org-id", required=True)
    p.add_argument("--by", default="ops", help="操作者（审计留痕）")
    p.set_defaults(func=cmd_grant_add)

    p = sub.add_parser("grant-revoke", help="撤销某人对某个主体的授权（立刻不可选）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--user-id", required=True, help="企微 userid")
    p.add_argument("--org-id", required=True)
    p.add_argument("--by", default="ops", help="操作者（审计留痕）")
    p.set_defaults(func=cmd_grant_revoke)

    p = sub.add_parser("bind-list", help="列群 / 单聊的主体绑定（会话范围，不是授权）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--chat-type", choices=("group", "single"), default=None)
    p.add_argument("--chat-id", default=None, help="只看某个群")
    p.add_argument("--user-id", default=None, help="只看某个单聊用户")
    p.add_argument("--include-disabled", action="store_true", help="连已停用的绑定一起列出")
    p.set_defaults(func=cmd_bind_list)

    p = sub.add_parser("bind-add", help="绑定群 / 单聊的可用主体范围")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--chat-type", required=True, choices=("group", "single"))
    p.add_argument("--chat-id", default=None, help="群聊 chatid（单聊不要给）")
    p.add_argument("--user-id", default=None, help="单聊 userid（群聊不要给）")
    p.add_argument("--org-id", action="append", default=None, help="主体 org_id，可重复给多个")
    p.add_argument("--all", action="store_true", help="群聊显式全绑定（scope=all）")
    p.add_argument(
        "--confirm-internal-admin-group",
        action="store_true",
        help="确认该群是内部管理群（scope=all 必填）",
    )
    p.add_argument("--default", action="store_true", help="单聊默认主体（一次只能绑一个主体）")
    p.add_argument("--by", default="ops", help="操作者（审计留痕）")
    p.set_defaults(func=cmd_bind_add)

    p = sub.add_parser("bind-remove", help="移除群 / 单聊的主体绑定（逻辑停用）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument("--chat-type", required=True, choices=("group", "single"))
    p.add_argument("--chat-id", default=None, help="群聊 chatid（单聊不要给）")
    p.add_argument("--user-id", default=None, help="单聊 userid（群聊不要给）")
    p.add_argument("--org-id", action="append", default=None, help="主体 org_id，可重复给多个")
    p.add_argument("--all", action="store_true", help="移除群聊的 scope=all 全绑定")
    p.add_argument("--by", default="ops", help="操作者（审计留痕）")
    p.set_defaults(func=cmd_bind_remove)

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
    p.add_argument(
        "--confirm",
        action="store_true",
        help="走一遍群内确认路由（第一句上膛、第二句提交；allow_confirm=false 时会被闸门拦住）",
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

    p = sub.add_parser("serve-console", help="启动本机看板（独立进程，只绑回环）")
    p.add_argument("--config", required=True)
    p.add_argument("--key-file")
    p.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="监听地址，只允许 127.0.0.1 / localhost（禁止 0.0.0.0）",
    )
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"默认 {DEFAULT_PORT}")
    p.add_argument(
        "--token-file",
        default=DEFAULT_TOKEN_FILE,
        help=f"口令落盘路径（默认 {DEFAULT_TOKEN_FILE}；覆盖写，仅本机可读）",
    )
    p.add_argument(
        "--open-browser",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="启动成功后自动用默认浏览器打开看板（默认开启；用 --no-open-browser 关闭）",
    )
    p.set_defaults(func=cmd_serve_console)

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
