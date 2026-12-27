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
class Settings:
    """运行时只读视图（与契约字段一一对应，不做业务推导）。"""

    tenant_id: str
    corpid: str
    agent_id: str
    wecom_secret_ref: str
    wecom_ws_endpoint: str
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
            wecom_secret_ref=str(_optional(document, "wecom.secret_ref", "")),
            wecom_ws_endpoint=str(_optional(document, "wecom.ws_endpoint", "")),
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
            document=MappingProxyType(dict(document)),
        )
