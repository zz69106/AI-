"""开票车道的只读工具 stub（S2 用，S4 再接真柠檬云）。

三个工具都**不接真柠檬云**，返回值带 ``STUB-`` 前缀：

- ``search_customer``：按名称/税号查客户；
- ``get_customer``：按客户 ID 查税号；
- ``quote_invoice``：按客户 + 含税金额做试算（金额/税额由代码算）。

硬约束：客户名称与税号只能从这里的返回值里取。模型输出的购方信息若对不上
任何工具事实，一律在 ``IntentResolver`` 被拦下，不会写成 invoice_task。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from app.orchestrator.money import AmountError, split_amount, yuan_to_cent

STUB_PREFIX = "STUB-"

_CUSTOMERS: tuple[dict[str, str], ...] = (
    {
        "customer_id": "STUB-CUST-001",
        "buyer_name": "杭州测试贸易有限公司",
        "buyer_tax_no": "91330100MA2TEST01X",
    },
    {
        "customer_id": "STUB-CUST-002",
        "buyer_name": "宁波示例服务有限公司",
        "buyer_tax_no": "91330200MA2DEMO02Y",
    },
    {
        "customer_id": "STUB-CUST-003",
        "buyer_name": "杭州第二示例有限公司",
        "buyer_tax_no": "91330100MA2ABCDE2Y",
    },
)


@dataclass(frozen=True)
class ToolResult:
    name: str
    ok: bool
    payload: Mapping[str, Any]

    @property
    def error(self) -> str | None:
        if self.ok:
            return None
        return str(self.payload.get("error") or "工具调用失败（未返回原因）")


def _norm_tax_no(value: str) -> str:
    return "".join(str(value or "").split()).upper()


def _norm_name(value: str) -> str:
    return "".join(str(value or "").split())


def customer_facts(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    """从工具返回里抽取「客户事实」，供 IntentResolver 做防编造校验。"""
    facts: list[dict[str, str]] = []
    candidates: list[Any] = []
    if isinstance(payload.get("customer"), Mapping):
        candidates.append(payload["customer"])
    if isinstance(payload.get("customers"), list):
        candidates.extend(payload["customers"])
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        customer_id = str(item.get("customer_id") or "")
        name = str(item.get("buyer_name") or "")
        tax_no = str(item.get("buyer_tax_no") or "")
        if customer_id and name and tax_no:
            facts.append({"customer_id": customer_id, "buyer_name": name, "buyer_tax_no": tax_no})
    return facts


class StubInvoiceTools:
    """只读工具集合；``call`` 返回结构化结果，不抛业务异常。"""

    def __init__(self, *, tax_rate: Decimal = Decimal("0.06")) -> None:
        self.tax_rate = tax_rate

    def specs(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "search_customer",
                    "description": "按购方名称或税号查询客户（只读）。返回的客户名称与税号是唯一可用的事实来源。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "购方名称或税号"},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_customer",
                    "description": "按客户 ID 查询客户名称与税号（只读）。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "customer_id": {"type": "string", "description": "search_customer 返回的 customer_id"},
                        },
                        "required": ["customer_id"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "quote_invoice",
                    "description": "按客户与含税金额试算（只读）。金额与税额由代码计算，模型不要自行计算。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "customer_id": {"type": "string"},
                            "amount_yuan": {"type": "string", "description": "含税总金额，单位元"},
                            "invoice_type": {"type": "string", "enum": ["数电普票", "数电专票"]},
                            "item_name": {"type": "string", "description": "商品或服务名称，默认服务费"},
                        },
                        "required": ["customer_id", "amount_yuan", "invoice_type"],
                        "additionalProperties": False,
                    },
                },
            },
        ]

    def call(self, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        if name == "search_customer":
            return self._search_customer(arguments)
        if name == "get_customer":
            return self._get_customer(arguments)
        if name == "quote_invoice":
            return self._quote_invoice(arguments)
        return ToolResult(
            name=name,
            ok=False,
            payload={"ok": False, "error": f"未知工具：{name}", "provider": "stub"},
        )

    # --- 工具实现 -----------------------------------------------------------

    def _search_customer(self, arguments: Mapping[str, Any]) -> ToolResult:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return ToolResult(
                name="search_customer",
                ok=False,
                payload={"ok": False, "error": "search_customer 缺少 query", "provider": "stub"},
            )
        q_tax = _norm_tax_no(query)
        q_name = _norm_name(query)
        matches = [
            dict(item)
            for item in _CUSTOMERS
            if (q_tax and _norm_tax_no(item["buyer_tax_no"]) == q_tax)
            or (q_name and q_name in _norm_name(item["buyer_name"]))
        ]
        return ToolResult(
            name="search_customer",
            ok=True,
            payload={"ok": True, "customers": matches, "provider": "stub"},
        )

    def _get_customer(self, arguments: Mapping[str, Any]) -> ToolResult:
        customer_id = str(arguments.get("customer_id") or "").strip()
        for item in _CUSTOMERS:
            if item["customer_id"] == customer_id:
                return ToolResult(
                    name="get_customer",
                    ok=True,
                    payload={"ok": True, "customer": dict(item), "provider": "stub"},
                )
        return ToolResult(
            name="get_customer",
            ok=False,
            payload={"ok": False, "error": f"客户不存在：{customer_id}", "provider": "stub"},
        )

    def _quote_invoice(self, arguments: Mapping[str, Any]) -> ToolResult:
        customer_id = str(arguments.get("customer_id") or "").strip()
        customer = next((item for item in _CUSTOMERS if item["customer_id"] == customer_id), None)
        if customer is None:
            return ToolResult(
                name="quote_invoice",
                ok=False,
                payload={"ok": False, "error": f"客户不存在：{customer_id}", "provider": "stub"},
            )
        try:
            amount_with_tax = yuan_to_cent(arguments.get("amount_yuan"))
        except AmountError as exc:
            return ToolResult(
                name="quote_invoice",
                ok=False,
                payload={"ok": False, "error": str(exc), "provider": "stub"},
            )
        net, tax = split_amount(amount_with_tax, self.tax_rate)
        seed = json.dumps(
            {"customer_id": customer_id, "amount": amount_with_tax, "rate": str(self.tax_rate)},
            ensure_ascii=False,
            sort_keys=True,
        )
        quote_id = STUB_PREFIX + "Q-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        return ToolResult(
            name="quote_invoice",
            ok=True,
            payload={
                "ok": True,
                "quote_id": quote_id,
                "customer": dict(customer),
                "amount_with_tax": amount_with_tax,
                "amount_total": net,
                "tax_total": tax,
                "tax_rate": float(self.tax_rate),
                "provider": "stub",
            },
        )


def tool_names(specs: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    names: list[str] = []
    for spec in specs:
        function = spec.get("function")
        if isinstance(function, Mapping) and function.get("name"):
            names.append(str(function["name"]))
    return tuple(names)
