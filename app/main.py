"""启动装配（唯一的组装点）。

``boot`` 的顺序就是骨架方案 §6 的启动顺序：

    读配置 → 验签（失败即 CFG-5002） → 契约校验 → 投影 Settings
    → 打开运行库 → 迁移 → 完整性/磁盘/备份闸门 → 组装端口与业务层

任何一步失败都抛 ``AppError``，进程不进入"带病运行"状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.adapters.invoice_tools_lemon import build_invoice_tools
from app.adapters.lemon_write_cli import LemonWriteCli, LemonWriteConfig
from app.adapters.lemon_stub import LemonStub
from app.adapters.model_client import DeepSeekClient, ModelClient
from app.archive.service import ArchiveService
from app.backup.service import BackupService
from app.clock import Clock, SystemClock
from app.config.loader import LoadedConfig, load_config
from app.config.secrets import SecretProvider, resolve_provider
from app.domain.state_machine import StateMachine
from app.errors import AppError
from app.gateway.confirm_route import ConfirmRouter
from app.gateway.reply import ConsoleReplySink, ReplySink
from app.gateway.session import SessionGateway
from app.ops.health import HealthReport, startup_check
from app.orchestrator.intent import IntentResolver
from app.orchestrator.pipeline import InvoicePipeline
from app.orchestrator.ports import AuthPort, ConfirmPort, DraftPort
from app.storage.db import Database
from app.storage.migrate import apply_migrations
from app.storage.repo_archive import ArchiveRepo
from app.storage.repo_backup import BackupRepo
from app.storage.repo_binding import ChatBindingRepo
from app.storage.repo_health import HealthRepo
from app.storage.repo_last_message import ChatLastMessageRepo
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_media import MediaCacheRepo
from app.storage.repo_notify import PendingNotifyRepo
from app.storage.repo_org import OrgRepo
from app.storage.repo_task import TaskRepo
from app.storage.repo_ticket import TicketRepo


@dataclass
class App:
    config: LoadedConfig
    db: Database
    tasks: TaskRepo
    tickets: TicketRepo
    ledger: LedgerRepo
    orgs: OrgRepo
    bindings: ChatBindingRepo
    last_messages: ChatLastMessageRepo
    health: HealthRepo
    archive_repo: ArchiveRepo
    backup_repo: BackupRepo
    media_cache: MediaCacheRepo
    notify: PendingNotifyRepo
    state_machine: StateMachine
    pipeline: InvoicePipeline
    gateway: SessionGateway
    intent: IntentResolver
    model: ModelClient
    invoice_tools: Any
    archive: ArchiveService
    backup: BackupService
    secrets: SecretProvider | None
    clock: Clock
    report: HealthReport

    @property
    def settings(self):
        return self.config.settings

    def close(self) -> None:
        self.db.close()


def build_lemon_cli(settings, provider: SecretProvider | None) -> LemonWriteCli:
    """真柠檬云 CLI 适配器（草稿与提交共用同一份，节流状态共享）。

    配置要真调柠檬云（``lemon.mode=real`` 或 ``allow_confirm=true``）却缺配置/缺凭据时
    **拒绝启动**，不允许悄悄退回桩——那会让人以为在真开票。
    """
    lemon = settings.lemon
    if not lemon.cli_ready:
        raise AppError(
            "CFG-5002",
            "需要真调柠檬云 CLI，但 lemon 配置不完整："
            "需要 launcher_path / runtime_dir / workspace_dir / cache_dir / api_key_ref",
            doc_ref="§3.4",
        )
    if not Path(lemon.launcher_path).is_file():
        raise AppError(
            "CFG-5002",
            "lemon CLI 的 launcher_path 指向的文件不存在；拒绝启动（不允许带病真开票）",
            doc_ref="§3.4",
        )
    if provider is None:
        raise AppError(
            "CFG-5001",
            "需要真调柠檬云 CLI，但当前没有可用的凭据通道（DPAPI / 环境变量），拒绝启动",
            doc_ref="§3.4",
        )
    return LemonWriteCli(
        LemonWriteConfig(
            launcher=lemon.launcher_path,
            runtime_dir=lemon.runtime_dir,
            workspace_dir=lemon.workspace_dir,
            cache_dir=lemon.cache_dir,
            target_version=lemon.target_version or "0.1.10",
            api_key=provider.get(lemon.api_key_ref),
            timeout_seconds=lemon.timeout_seconds,
            throttle_seconds=lemon.throttle_seconds,
        )
    )


def boot(
    config_path: str | Path,
    *,
    key_file: str | Path | None = None,
    allow_env_secrets: bool = False,
    clock: Clock | None = None,
    sink: ReplySink | None = None,
    model_client: ModelClient | None = None,
    invoice_tools: Any | None = None,
    lemon: Any | None = None,
    submit: ConfirmPort | None = None,
    draft: DraftPort | None = None,
    auth: AuthPort | None = None,
) -> App:
    active_clock = clock or SystemClock()
    provider = resolve_provider(allow_env=allow_env_secrets)
    loaded = load_config(config_path, key_file=key_file, provider=provider)
    settings = loaded.settings

    settings.archive_path.mkdir(parents=True, exist_ok=True)
    db = Database(settings.runtime_db_path)
    apply_migrations(db, clock=active_clock)

    health = HealthRepo()
    report = startup_check(
        db=db, health=health, settings=settings, clock=active_clock, provider=provider
    )

    tasks = TaskRepo()
    tickets = TicketRepo()
    ledger = LedgerRepo()
    orgs = OrgRepo()
    bindings = ChatBindingRepo()
    last_messages = ChatLastMessageRepo()
    archive_repo = ArchiveRepo()
    backup_repo = BackupRepo()
    media_cache = MediaCacheRepo()
    notify = PendingNotifyRepo()
    state_machine = StateMachine(db, tasks, ledger, active_clock)
    archive = ArchiveService(
        db=db,
        tasks=tasks,
        archive_repo=archive_repo,
        ledger=ledger,
        clock=active_clock,
        settings=settings,
    )
    backup = BackupService(
        db=db,
        health=health,
        repo=backup_repo,
        settings=settings,
        clock=active_clock,
        provider=provider,
    )
    tools = invoice_tools or build_invoice_tools(settings, provider)
    model = model_client or DeepSeekClient(
        endpoint=settings.model_endpoint,
        model_name=settings.model_name,
        api_key_ref=settings.model_api_key_ref,
        provider=provider,
        timeout_ms=settings.model_timeout_ms,
    )
    intent = IntentResolver(model=model, tools=tools, settings=settings, clock=active_clock)
    # 只读/写两侧的柠檬云适配器分开装配：``lemon`` 是 S4 只读工具那侧的客户端，
    # ``lemon_port`` 是编排层看到的提交端口（默认桩，allow_confirm=true 才换真 CLI）。
    lemon_port = lemon if lemon is not None else LemonStub()

    # 真 CLI 只装配一次：草稿与提交共用同一个适配器（节流窗口共享，避免 42902）
    cli_holder: dict[str, LemonWriteCli] = {}

    def real_cli() -> LemonWriteCli:
        if "cli" not in cli_holder:
            cli_holder["cli"] = build_lemon_cli(settings, provider)
        return cli_holder["cli"]

    submit_port = submit
    if submit_port is None:
        submit_port = real_cli() if settings.lemon.allow_confirm else LemonStub()
    draft_port = draft
    if draft_port is None:
        draft_port = real_cli() if settings.lemon.mode == "real" else LemonStub()

    pipeline = InvoicePipeline(
        db=db,
        state_machine=state_machine,
        tasks=tasks,
        tickets=tickets,
        orgs=orgs,
        ledger=ledger,
        health=health,
        lemon=lemon_port,
        settings=settings,
        clock=active_clock,
        archive=archive,
        bindings=bindings,
        submit=submit_port,
        draft=draft_port,
        auth=auth,
    )
    confirms = ConfirmRouter(
        db=db, tasks=tasks, pipeline=pipeline, ledger=ledger, clock=active_clock
    )
    gateway = SessionGateway(
        db=db,
        ledger=ledger,
        pipeline=pipeline,
        state_machine=state_machine,
        intent=intent,
        settings=settings,
        clock=active_clock,
        sink=sink or ConsoleReplySink(),
        last_messages=last_messages,
        confirms=confirms,
    )
    return App(
        config=loaded,
        db=db,
        tasks=tasks,
        tickets=tickets,
        ledger=ledger,
        orgs=orgs,
        bindings=bindings,
        last_messages=last_messages,
        health=health,
        archive_repo=archive_repo,
        backup_repo=backup_repo,
        media_cache=media_cache,
        notify=notify,
        state_machine=state_machine,
        pipeline=pipeline,
        gateway=gateway,
        intent=intent,
        model=model,
        invoice_tools=tools,
        archive=archive,
        backup=backup,
        secrets=provider,
        clock=active_clock,
        report=report,
    )


def describe(app: App) -> dict[str, Any]:
    return {
        "tenant_id": app.settings.tenant_id,
        "runtime_db": str(app.settings.runtime_db_path),
        "archive": str(app.settings.archive_path),
        "health": app.report.as_dict(),
    }
