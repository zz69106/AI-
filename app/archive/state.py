"""存档状态机（S3）：``archive_state`` 单向流转的唯一一份定义。

| 当前 | 允许到达 |
|---|---|
| ``PENDING`` | ``ARCHIVED`` / ``ARCHIVE_FAILED`` / ``CONFLICT`` |
| ``ARCHIVED`` | ``CONFLICT``（同一任务再次落盘，不覆盖已有产物） |
| ``ARCHIVE_FAILED`` | ``CONFLICT``（同上） |
| ``CONFLICT`` | 无（人工处置） |

**不得回退**：任何状态都不允许回到 ``PENDING``。库层另有触发器
``trg_task_archive_state_guard`` / ``trg_archive_object_state_guard`` 兜底（0002 迁移）。
"""

from __future__ import annotations

from app.errors import AppError

PENDING = "PENDING"
ARCHIVED = "ARCHIVED"
ARCHIVE_FAILED = "ARCHIVE_FAILED"
CONFLICT = "CONFLICT"

STATES = (PENDING, ARCHIVED, ARCHIVE_FAILED, CONFLICT)
TERMINAL_STATES = frozenset({ARCHIVED, ARCHIVE_FAILED, CONFLICT})

ARCHIVE_TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({ARCHIVED, ARCHIVE_FAILED, CONFLICT}),
    ARCHIVED: frozenset({CONFLICT}),
    ARCHIVE_FAILED: frozenset({CONFLICT}),
    CONFLICT: frozenset(),
}

ONEWAY_RULE = "INV-ARCHIVE-STATE-ONEWAY"


def can_transition(previous: str, following: str) -> bool:
    if previous == following:
        return True
    return following in ARCHIVE_TRANSITIONS.get(previous, frozenset())


def ensure_transition(previous: str, following: str) -> None:
    """状态不合法时抛 ``AppError``（稳定规则 ID，不虚构 ``ARCH-xxxx`` 码）。"""
    if previous not in ARCHIVE_TRANSITIONS:
        raise AppError(ONEWAY_RULE, f"未知存档状态：{previous!r}", doc_ref="§4.2.5")
    if not can_transition(previous, following):
        raise AppError(
            ONEWAY_RULE,
            f"存档状态不可从 {previous} 变为 {following}（单向流转，不得回退）",
            doc_ref="§4.2.5",
        )
