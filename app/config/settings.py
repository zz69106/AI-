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
    runtime_db_path: Path
    archive_path: Path
    authorized_confirmer_ids: tuple[str, ...]
    max_amount_per_invoice: int
    daily_limit: int
    confirm_mode: str
    disk_min_free_pct: int
    disk_warn_pct: int
    backup_freeze_after_days: int
    telemetry_enabled: bool
    lemon: LemonSettings
    document: Mapping[str, Any]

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
        return cls(
            tenant_id=str(_require(document, "tenant_id")),
            corpid=str(_require(document, "wecom.corpid")),
            agent_id=str(_require(document, "wecom.agent_id")),
            runtime_db_path=_path(document, "storage.local_runtime.path", base_dir),
            archive_path=_path(document, "storage.local_archive.path", base_dir),
            authorized_confirmer_ids=confirmers,
            max_amount_per_invoice=int(_require(document, "invoice.max_amount_per_invoice")),
            daily_limit=int(_optional(document, "invoice.daily_limit", 0)),
            confirm_mode=str(_require(document, "invoice.confirm_mode")),
            disk_min_free_pct=disk_min,
            disk_warn_pct=disk_warn,
            backup_freeze_after_days=int(_optional(document, "storage.backup.freeze_after_days", 14)),
            telemetry_enabled=bool(_optional(document, "ops.telemetry.enabled", False)),
            lemon=_lemon_settings(document, base_dir),
            document=MappingProxyType(dict(document)),
        )


def _lemon_settings(document: Mapping[str, Any], base_dir: Path) -> LemonSettings:
    """``lemon`` 段缺省即「真开票关闭」；只在这里做一次类型校验，避免闸门被字符串绕过。"""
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

    mode = str(raw.get("mode") or "stub").strip().lower()
    if mode not in ("stub", "real"):
        raise AppError(
            "CFG-5002",
            f"lemon.mode 只能是 stub / real（当前 {mode!r}）；不猜、不模糊匹配",
            doc_ref="§3.4",
        )

    def _dir(name: str) -> str:
        value = raw.get(name)
        if not value:
            return ""
        candidate = Path(str(value))
        return str(candidate if candidate.is_absolute() else (base_dir / candidate).resolve())

    return LemonSettings(
        mode=mode,
        allow_confirm=allow,
        launcher_path=str(raw.get("launcher_path") or ""),
        runtime_dir=_dir("runtime_dir"),
        workspace_dir=_dir("workspace_dir"),
        cache_dir=_dir("cache_dir"),
        target_version=str(raw.get("target_version") or ""),
        api_key_ref=str(raw.get("api_key_ref") or ""),
        timeout_seconds=int(raw.get("timeout_seconds") or 420),
        throttle_seconds=float(raw.get("throttle_seconds") or 3.0),
    )
