"""M2 对外端口（Protocol）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol

# 提交结果四分类：成功 / 确定失败（可重试） / 需登录（未提交） / 不确定
CONFIRM_OUTCOMES = frozenset({"SUCCEEDED", "FAILED_RETRYABLE", "NEED_AUTH", "UNKNOWN"})

# 草稿结果分类：成功 / 参数不全（确定失败） / 客户不存在（确定失败） / 限流（可重试） / CLI 故障（可重试）
DRAFT_OUTCOMES = frozenset(
    {"DRAFTED", "INVALID_ARGUMENT", "BUYER_NOT_FOUND", "RATE_LIMITED", "CLI_FAILURE"}
)


@dataclass(frozen=True)
class QuoteResult:
    quote_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DraftRequest:
    """生成草稿的入参：只带业务槽位，不带任何凭据（API Key 留在适配层）。

    ``input_path`` 由编排层给定且**按 task_id 固定**，这样同一任务重试多少次都只覆盖同一个
    输入文件，不会在 workspace 里堆出多份。
    """

    task_id: str
    org_id: str
    seller_tax_no: str
    buyer_name: str
    buyer_tax_no: str
    invoice_type: str
    items: tuple[Mapping[str, Any], ...]
    amount_with_tax: int
    input_path: Path


@dataclass(frozen=True)
class DraftResult:
    """草稿结果。

    ``retryable=False`` 表示「确定失败、重试也没用」（参数不全 / 客户不存在），
    编排层据此让人去改口径；``True`` 表示环境或 CLI 的临时故障，可以原样重试。
    ``task_file`` 是柠檬云产出的任务文件路径——**只在库里存路径，不存正文**。
    """

    outcome: str
    retryable: bool = True
    draft_ref: str = ""                     # 桩模式为 STUB-D-…；真模式为任务文件路径
    task_file: str = ""
    error_code: str = ""
    message: str = ""
    validation_passed: bool = False
    validation_errors: tuple[str, ...] = ()
    preview_summary: Mapping[str, Any] = field(default_factory=dict)
    raw: Mapping[str, Any] = field(default_factory=dict)   # 已脱敏
    exit_code: int | None = None
    timed_out: bool = False

    def __post_init__(self) -> None:
        if self.outcome not in DRAFT_OUTCOMES:
            raise ValueError(f"未知草稿结果分类：{self.outcome!r}")


@dataclass(frozen=True)
class ConfirmRequest:
    """提交开票的入参：只带提交必需字段，不带任何凭据（API Key 留在适配层）。"""

    task_id: str
    task_file: str
    seller_name: str
    seller_tax_no: str
    buyer_name: str
    buyer_tax_no: str
    invoice_type: str
    amount_with_tax: int
    items: tuple[Mapping[str, Any], ...]
    attempt: int
    download_dir: Path


@dataclass(frozen=True)
class ConfirmResult:
    """提交结果。

    ``outcome`` 只能是 ``CONFIRM_OUTCOMES`` 之一；``submitted`` 表示「是否可能已提交到税局」——
    它是判断能否安全重试的唯一依据，不确定时一律填 ``True``。
    """

    outcome: str
    submitted: bool
    invoice_no: str = ""
    invoice_date: str = ""
    pdf_path: str = ""          # 适配层已落地到本地，绝对路径；由编排层换成存档相对路径
    ofd_path: str = ""
    pdf_sha256: str = ""
    error_code: str = ""
    message: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)   # 已脱敏的原始回执摘要
    exit_code: int | None = None
    timed_out: bool = False
    missing_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.outcome not in CONFIRM_OUTCOMES:
            raise ValueError(f"未知提交结果分类：{self.outcome!r}")


class LemonPort(Protocol):
    """M3 适配层：只做翻译与限流，不做业务判断（§2.3）。"""

    def health(self) -> Mapping[str, Any]: ...

    def quote(self, request: Mapping[str, Any]) -> QuoteResult: ...

    def draft(self, request: DraftRequest) -> DraftResult: ...


class DraftPort(Protocol):
    """草稿生成端口（柠檬云 ``issue-batch-invoice-info-check``）：只翻译与解析，不做闸门。"""

    def draft(self, request: DraftRequest) -> DraftResult: ...


class ConfirmPort(Protocol):
    """真提交开票（不可逆动作）：本端口只负责调用与解析，闸门与状态由编排层负责。"""

    def confirm(self, request: ConfirmRequest) -> ConfirmResult: ...


class AuthPort(Protocol):
    """M4：只暴露登录态结论，不暴露 cookie 与码值（§3.3）。"""

    def snapshot(self) -> Mapping[str, Any]: ...

    def require_valid(self) -> None: ...
