"""意图解析后的槽位与模型调用留痕。

骨架阶段的 ``Slots`` 只有完整槽位；S2 需要同时表达「已核验的部分 + 还缺什么」，
因此这里把槽位拆成不可变的 ``InvoiceExtraction``，缺失项用 ``missing`` 明确列出。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class InvoiceExtraction:
    """模型抽取并经过代码校验的槽位。

    ``buyer_name`` / ``buyer_tax_no`` 只允许来自工具返回的客户事实；
    ``amount_with_tax`` 只保存模型抽取的含税金额（分），不含税与税额由代码另算。
    """

    buyer_name: str = ""
    buyer_tax_no: str = ""
    amount_with_tax: int | None = None
    invoice_type: str = "数电普票"
    item_name: str = "服务费"
    customer_id: str = ""
    missing: tuple[str, ...] = ()
    clarify_question: str = ""
    buyer_verified: bool = False
    model_confidence: float | None = None


@dataclass(frozen=True)
class IntentOutcome:
    """一次模型解析的结果。

    ``lane`` 为 ``None`` 表示模型不可用（没有产生任何 tool call，无法判定车道）。
    """

    lane: str | None
    reply_text: str | None = None
    extraction: InvoiceExtraction | None = None
    blocked_code: str | None = None
    blocked_text: str | None = None
    failure_code: str | None = None
    failure_text: str | None = None
    tool_calls: tuple[Mapping[str, Any], ...] = field(default_factory=tuple)
    model_input_hash: str = ""
    model_output_hash: str = ""
    model_confidence: float | None = None

    @property
    def is_chat(self) -> bool:
        return self.lane == "chat"

    @property
    def is_blocked(self) -> bool:
        return self.blocked_code is not None

    @property
    def has_failure(self) -> bool:
        return bool(self.failure_text)
