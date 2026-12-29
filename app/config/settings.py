"""``config/1`` → 代码结构。

做法（骨架方案 §4.2）：

1. 配置原文先过契约校验（``contracts.validator.validate``），不做字段裁剪；
2. 再投影成冻结的 ``Settings``——**代码只读 Settings，不读原始 dict**，
   避免各处 ``doc["storage"]["local_runtime"]["path"]`` 这种散落取值；
3. 相对路径按配置文件所在目录解析（换机迁移后目录整体搬走仍可用）。

刻意不做：给 ``Config`` 建一整套 pydantic 模型。契约已经是唯一真值，
再镜像一层会带来"两份字段定义"的漂移风险。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from app.errors import AppError


def _require(document: Mapping[str, Any], path: str) -> Any:
    node: Any = document
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            raise AppError("CFG-5002", f"配置缺少必需项 {path}", doc_ref="§3.4")
        node = node[part]
    return node


def _optional(document: Mapping[str, Any], path: str, default: Any) -> Any:
    node: Any = document
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return default
        node = node[part]
    return default if node is None else node


def _path(document: Mapping[str, Any], key: str, base_dir: Path) -> Path:
    raw = str(_require(document, key)).strip()
    if not raw:
        raise AppError("CFG-5002", f"配置项 {key} 为空", doc_ref="§3.4")
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else (base_dir / candidate).resolve()


def _optional_path(document: Mapping[str, Any], key: str, base_dir: Path) -> str:
    """可缺省的路径：空串表示"未配置"（stub 模式下合法），相对路径按配置目录解析。"""
    raw = str(_optional(document, key, "") or "").strip()
    if not raw:
        return ""
    candidate = Path(raw)
    return str(candidate if candidate.is_absolute() else (base_dir / candidate).resolve())


LEMON_MODES = ("stub", "real")
LEMON_REQUIRED_WHEN_REAL = (
    "launcher_path",
    "runtime_dir",
    "workspace_dir",
    "cache_dir",
    "api_key_ref",
)


@dataclass(frozen=True)
class LemonSettings:
    """柠檬云 CLI 配置（``config/1`` 的 ``lemon`` 段）。

    ``allow_confirm`` 是「真提交开票」的总闸门，**默认 False**：
    缺省、写错类型、旧配置没这一段，都按关闭处理——宁可不做也不做错。

    ``mode`` 决定草稿阶段走桩还是走真 CLI，**默认 stub**：
    只有显式写 ``real``（且 CLI 配置完整）才会真的去柠檬云生成任务文件。
    """

    mode: str = "stub"
    allow_confirm: bool = False
    launcher_path: str = ""
    runtime_dir: str = ""
    workspace_dir: str = ""
    cache_dir: str = ""
    target_version: str = ""
    api_key_ref: str = ""
    timeout_seconds: int = 420
    throttle_seconds: float = 3.0

    @property
    def cli_ready(self) -> bool:
        return all(
            (
                self.launcher_path.strip(),
                self.runtime_dir.strip(),
                self.workspace_dir.strip(),
                self.cache_dir.strip(),
                self.api_key_ref.strip(),
            )
        )


@dataclass(frozen=True)
class Settings:
    """运行时只读视图（与契约字段一一对应，不做业务推导）。"""

    tenant_id: str
    corpid: str
    agent_id: str
    wecom_secret_ref: str
    wecom_ws_endpoint: str
    model_provider: str
    model_endpoint: str
    model_name: str
    model_api_key_ref: str
    model_timeout_ms: int
    model_max_rounds: int
    redact_tax_no: bool
    redact_buyer_name: bool
    lemon_mode: str
    lemon_launcher_path: str
    lemon_runtime_dir: str
    lemon_workspace_dir: str
    lemon_cache_dir: str
    lemon_api_key_ref: str
    lemon_target_version: str
    lemon_throttle_seconds: float
    lemon_cache_ttl_seconds: int
    lemon_timeout_seconds: int
    lemon_allow_confirm: bool
    invoice_default_type: str
    tax_rate_policy: Mapping[str, str]
    runtime_db_path: Path
    archive_path: Path
    archive_layout: str
    archive_store_ofd: bool
    archive_store_xml: bool
    authorized_confirmer_ids: tuple[str, ...]
    max_amount_per_invoice: int
    daily_limit: int
    confirm_mode: str
    disk_min_free_pct: int
    disk_warn_pct: int
    backup_enabled: bool
    backup_target_ref: str
    backup_key_ref: str
    backup_verify_after_write: bool
    backup_retention_full_weeks: int
    backup_daily_incremental_at: str
    backup_weekly_full_at: str
    backup_freeze_after_days: int
    telemetry_enabled: bool
    lemon: LemonSettings
    document: Mapping[str, Any]

    def tax_rate_for(self, item_name: str) -> Decimal:
        raw = self.tax_rate_policy.get(item_name) or self.tax_rate_policy.get("服务费") or "0.06"
        try:
            rate = Decimal(str(raw))
        except InvalidOperation as exc:
            raise AppError("CFG-5002", f"税率配置不是合法数字：{raw!r}", doc_ref="§3.4") from exc
        if rate < 0 or rate >= 1:
            raise AppError("CFG-5002", f"税率必须在 [0,1) 内：{raw!r}", doc_ref="§3.4")
        return rate

    @classmethod
    def from_document(cls, document: Mapping[str, Any], *, base_dir: Path) -> "Settings":
        confirmers = tuple(str(x) for x in (_require(document, "invoice.authorized_confirmer_ids") or []))
        disk_min = int(_require(document, "storage.capacity.disk_min_free_pct"))
        disk_warn = int(_require(document, "storage.capacity.disk_warn_pct"))
        if disk_min >= disk_warn:
            raise AppError(
                "CFG-5002",
                f"磁盘阈值倒挂：disk_min_free_pct={disk_min} 必须小于 disk_warn_pct={disk_warn}",
                doc_ref="§3.4",
            )
        layout = str(_optional(document, "storage.local_archive.layout", "by_year"))
        if layout != "by_year":
            raise AppError("CFG-5002", f"存档布局只支持 by_year，当前 {layout!r}", doc_ref="§3.4")

        lemon_mode = str(_optional(document, "lemon.mode", "stub")).strip() or "stub"
        if lemon_mode not in LEMON_MODES:
            raise AppError(
                "CFG-5002",
                f"lemon.mode 只支持 {' / '.join(LEMON_MODES)}，当前 {lemon_mode!r}",
                doc_ref="§3.4",
            )
        lemon_values = {
            "launcher_path": _optional_path(document, "lemon.launcher_path", base_dir),
            "runtime_dir": _optional_path(document, "lemon.runtime_dir", base_dir),
            "workspace_dir": _optional_path(document, "lemon.workspace_dir", base_dir),
            "cache_dir": _optional_path(document, "lemon.cache_dir", base_dir),
            "api_key_ref": str(_optional(document, "lemon.api_key_ref", "") or "").strip(),
        }
        if lemon_mode == "real":
            missing = [name for name in LEMON_REQUIRED_WHEN_REAL if not lemon_values[name]]
            if missing:
                raise AppError(
                    "CFG-5002",
                    "lemon.mode=real 但缺少必需配置："
                    + "、".join(f"lemon.{name}" for name in missing),
                    doc_ref="§3.4",
                )
        lemon_throttle = float(_optional(document, "lemon.throttle_seconds", 3.0))
        lemon_ttl = int(_optional(document, "lemon.cache_ttl_seconds", 300))
        lemon_timeout = int(_optional(document, "lemon.timeout_seconds", 120))
        if lemon_throttle < 0 or lemon_ttl < 0 or lemon_timeout <= 0:
            raise AppError(
                "CFG-5002",
                "lemon 段阈值非法：throttle_seconds/cache_ttl_seconds 不得为负，timeout_seconds 必须为正",
                doc_ref="§3.4",
            )
        lemon_target_version = str(_optional(document, "lemon.target_version", "0.1.10"))
        # 同一份 lemon 配置的两种视图（扁平字段给老代码，``lemon`` 对象给闸门）必须同源：
        # 先算出 ``lemon`` 对象，扁平字段从它取值，避免出现两个互相矛盾的结论。
        lemon_settings = _lemon_settings(
            document,
            mode=lemon_mode,
            launcher_path=lemon_values["launcher_path"],
            runtime_dir=lemon_values["runtime_dir"],
            workspace_dir=lemon_values["workspace_dir"],
            cache_dir=lemon_values["cache_dir"],
            api_key_ref=lemon_values["api_key_ref"],
            target_version=lemon_target_version,
            timeout_seconds=lemon_timeout,
            throttle_seconds=lemon_throttle,
        )
        return cls(
            tenant_id=str(_require(document, "tenant_id")),
            corpid=str(_require(document, "wecom.corpid")),
            agent_id=str(_require(document, "wecom.agent_id")),
            wecom_secret_ref=str(_optional(document, "wecom.secret_ref", "")),
            wecom_ws_endpoint=str(_optional(document, "wecom.ws_endpoint", "")),
            model_provider=str(_optional(document, "model.provider", "deepseek")),
            model_endpoint=str(_optional(document, "model.endpoint", "")),
            model_name=str(_optional(document, "model.model_name", "deepseek-chat")),
            model_api_key_ref=str(_optional(document, "model.api_key_ref", "model.api_key")),
            model_timeout_ms=int(_optional(document, "model.timeout_ms", 30000)),
            model_max_rounds=int(_optional(document, "model.max_rounds", 6)),
            redact_tax_no=bool(_optional(document, "model.redact_policy.tax_no", True)),
            redact_buyer_name=bool(_optional(document, "model.redact_policy.buyer_name", True)),
            lemon_mode=lemon_mode,
            lemon_launcher_path=lemon_values["launcher_path"],
            lemon_runtime_dir=lemon_values["runtime_dir"],
            lemon_workspace_dir=lemon_values["workspace_dir"],
            lemon_cache_dir=lemon_values["cache_dir"],
            lemon_api_key_ref=lemon_values["api_key_ref"],
            lemon_target_version=lemon_target_version,
            lemon_throttle_seconds=lemon_throttle,
            lemon_cache_ttl_seconds=lemon_ttl,
            lemon_timeout_seconds=lemon_timeout,
            lemon_allow_confirm=lemon_settings.allow_confirm,
            invoice_default_type=str(_optional(document, "invoice.default_type", "数电普票")),
            tax_rate_policy=MappingProxyType(
                {
                    str(key): str(value)
                    for key, value in (
                        _optional(document, "invoice.tax_rate_policy", {"服务费": "0.06"}) or {}
                    ).items()
                }
            ),
            runtime_db_path=_path(document, "storage.local_runtime.path", base_dir),
            archive_path=_path(document, "storage.local_archive.path", base_dir),
            archive_layout=layout,
            archive_store_ofd=bool(_optional(document, "storage.local_archive.store_ofd", True)),
            archive_store_xml=bool(_optional(document, "storage.local_archive.store_xml", True)),
            authorized_confirmer_ids=confirmers,
            max_amount_per_invoice=int(_require(document, "invoice.max_amount_per_invoice")),
            daily_limit=int(_optional(document, "invoice.daily_limit", 0)),
            confirm_mode=str(_require(document, "invoice.confirm_mode")),
            disk_min_free_pct=disk_min,
            disk_warn_pct=disk_warn,
            backup_enabled=bool(_optional(document, "storage.backup.enabled", True)),
            backup_target_ref=str(_optional(document, "storage.backup.target_ref", "")),
            backup_key_ref=str(_optional(document, "storage.backup.key_ref", "")),
            backup_verify_after_write=bool(
                _optional(document, "storage.backup.verify_after_write", True)
            ),
            backup_retention_full_weeks=int(
                _optional(document, "storage.backup.retention_full_weeks", 8)
            ),
            backup_daily_incremental_at=str(
                _optional(document, "storage.backup.daily_incremental_at", "02:00")
            ),
            backup_weekly_full_at=str(_optional(document, "storage.backup.weekly_full_at", "SUN 03:00")),
            backup_freeze_after_days=int(_optional(document, "storage.backup.freeze_after_days", 14)),
            telemetry_enabled=bool(_optional(document, "ops.telemetry.enabled", False)),
            lemon=lemon_settings,
            document=MappingProxyType(dict(document)),
        )


def _lemon_settings(
    document: Mapping[str, Any],
    *,
    mode: str,
    launcher_path: str,
    runtime_dir: str,
    workspace_dir: str,
    cache_dir: str,
    api_key_ref: str,
    target_version: str,
    timeout_seconds: int,
    throttle_seconds: float,
) -> LemonSettings:
    """``lemon`` 段缺省即「真开票关闭」「草稿走桩」；类型校验只在这里做一次。

    ``mode`` 与 ``allow_confirm`` 之外的所有字段都由调用方传进来（用的是 ``from_document``
    已经解析好的那份值），不在这里再读一次文档——两条读法一旦分叉，就会出现
    「只读工具能用、真开票说 launcher 不存在」这类互相矛盾的结论。
    """
    raw = _optional(document, "lemon", {}) or {}
    if not isinstance(raw, Mapping):
        raise AppError("CFG-5002", "配置项 lemon 必须是对象", doc_ref="§3.4")

    allow = raw.get("allow_confirm", False)
    if not isinstance(allow, bool):
        raise AppError(
            "CFG-5002",
            f"lemon.allow_confirm 必须为布尔值（当前 {allow!r}）；真开票闸门不接受字符串",
            doc_ref="§3.4",
        )

    return LemonSettings(
        mode=mode,
        allow_confirm=allow,
        launcher_path=launcher_path,
        runtime_dir=runtime_dir,
        workspace_dir=workspace_dir,
        cache_dir=cache_dir,
        target_version=target_version,
        api_key_ref=api_key_ref,
        timeout_seconds=timeout_seconds,
        throttle_seconds=throttle_seconds,
    )
