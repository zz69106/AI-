"""状态集合与迁移表 —— 直接复用 M0 契约层的定义，不复制一份。

理由：迁移表是契约的一部分（§3.2.1），在骨架里再抄一份，早晚会和 ``contracts/validator.py`` 漂移。
"""

from __future__ import annotations

from contracts.validator import (  # noqa: F401  (对外再导出)
    ALLOWED_TRANSITIONS,
    HANGING_STATES,
    ORG_REQUIRED_STATES,
    QUOTE_REQUIRED_STATES,
    TERMINAL_STATES,
)

ALL_STATES: tuple[str, ...] = (
    "RECEIVED",
    "PARSED",
    "NEED_CLARIFY",
    "NEED_ORG",
    "QUOTED",
    "DRAFTED",
    "AWAIT_CONFIRM",
    "WAIT_AUTH",
    "SUBMITTING",
    "FAILED_RETRYABLE",
    "UNKNOWN",
    "SUCCEEDED",
    "FAILED_FINAL",
    "CANCELLED",
    "EXPIRED",
)

# 主体绑定之后的状态：这些状态下 seller_name / seller_tax_no 必须已经确定
# （契约未写该约束，因 NEED_ORG 期间主体未定；这是实现层补充守卫，见骨架方案 §5.3）
POST_ORG_STATES = ORG_REQUIRED_STATES

# 允许迁移的目标集合（供文档与看板渲染用）
TARGETS: dict[str, frozenset[str]] = dict(ALLOWED_TRANSITIONS)


def is_terminal(state: str) -> bool:
    return state in TERMINAL_STATES


def is_hanging(state: str) -> bool:
    return state in HANGING_STATES


def require_known(state: str) -> str:
    if state not in ALL_STATES:
        raise ValueError(f"未知状态：{state!r}")
    return state
