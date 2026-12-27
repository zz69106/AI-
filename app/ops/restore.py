"""恢复后对账入口（S3 只留桩，不做完整实现）。

恢复（把备份还原回本机）之后必须核对：
运行库里的任务与存档目录里的产物是否一一对应、``archive_object`` 的哈希是否与文件一致、
``backup_run`` 与 ``last_verified_readable_at`` 是否还成立。

S3 只交付**入口**与稳定规则 ID，具体对账规则等恢复演练（§4.2.4）定稿后再实现；
现在调用它一定抛 ``RESTORE_RECONCILE_NOT_IMPLEMENTED``，避免"看起来对过账了"。
"""

from __future__ import annotations

from typing import Any, Sequence

from app.clock import Clock
from app.errors import AppError
from app.storage.db import Database
from app.storage.repo_health import HealthRepo

RECONCILE_STUB_RULE = "RESTORE_RECONCILE_NOT_IMPLEMENTED"


def reconcile_after_restore(
    *,
    db: Database,
    health: HealthRepo,
    clock: Clock,
    task_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """恢复后对账（桩）：等 §4.2.4 恢复演练口径确定后再实现。"""
    raise AppError(
        RECONCILE_STUB_RULE,
        "恢复后对账尚未实现（S3 只留入口）：请先按 §4.2.4 完成恢复演练口径，再补齐逐任务比对",
        doc_ref="§4.2.4③",
        detail={"task_ids": list(task_ids or [])},
    )
