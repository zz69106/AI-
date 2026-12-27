"""S4：三个只读工具的真柠檬云实现。

与 ``invoice_tools_stub`` 实现同一份 ``specs()``（见 ``TOOL_SPECS``），只换数据来源：

| 工具 | 真实现 |
|---|---|
| ``search_customer`` | 官方 CLI ``issue-search-enterprise --query <名称/税号>``（5 分钟缓存） |
| ``get_customer`` | 先查 5 分钟缓存里的 search 结果；ID 形如税号时再走一次 CLI 检索；税号必过 GB 32100 校验位 |
| ``quote_invoice`` | 同上解析客户事实 + **价税分离仍由代码计算**（金额只信代码，不信 CLI/模型） |

刻意没做（不属 S4）：

- 草稿/预览（``issue-batch-invoice-info-check``）与真提交（``issue-from-output``）；
- 销售方选择（``task-preflight-check``）——主体仍由点选凭证兑换，``org_id`` 不可变；
- 验证码、登录保障、文件回传。

真提交只留接口与开关：``confirm_invoice`` 默认抛 ``LM-4006``；即使 ``allow_confirm=true``，
S4 也不接真实现（抛 ``LEMON_CONFIRM_NOT_IMPLEMENTED``），必须用户在场单独做。
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

from contracts.validator import normalize_buyer_tax_no

from app.adapters.invoice_tools_stub import TOOL_SPECS, ToolResult
from app.adapters.lemon_cli import LemonCli, LemonCliConfig, LemonCliError
from app.errors import AppError
from app.orchestrator.money import AmountError, split_amount, yuan_to_cent

PROVIDER = "lemon-cli"
QUOTE_PREFIX = "LM-Q-"
INVOICE_TYPES = ("数电普票", "数电专票")

# GB 32100-2015 统一社会信用代码：字符集与加权因子（I/O/S/V/Z 不在字符集内）
USCC_CHARS = "0123456789ABCDEFGHJKLMNPQRTUWXY"
USCC_WEIGHTS = (1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28)

_ID_KEYS = ("customer_id", "customerId", "enterpriseId", "enterprise_id", "id", "uscc")
_NAME_KEYS = (
    "buyer_name",
    "buyerName",
    "enterpriseName",
    "enterprise_name",
    "name",
    "companyName",
    "purchaserName",
)
_TAX_KEYS = (
    "buyer_tax_no",
    "buyerTaxNo",
    "uscc",
    "taxNo",
    "tax_no",
    "creditCode",
    "taxpayerId",
    "nsrsbh",
)
#: 官方 CLI 的列表字段在不同子命令/版本下名字不一，按顺序探测（只认结构，不猜语义）
_LIST_KEYS = (
    "enterprises",
    "enterpriseList",
    "enterprise_list",
    "customers",
    "records",
    "rows",
    "items",
    "list",
    "data",
    "result",
)


def check_uscc(tax_no: str) -> tuple[bool, str]:
    """GB 32100 校验位校验；``(True, "ok")`` 表示合法。

    这是"查税号"能力里唯一不依赖网络的硬校验：税号不合法就不要继续开票。
    """
    text = "".join(str(tax_no or "").split()).upper()
    if len(text) != 18:
        return False, f"长度应为 18 位，实际 {len(text)} 位"
    for char in text:
        if char not in USCC_CHARS:
            return False, f"含非法字符 {char!r}（I/O/S/V/Z 不在字符集内）"
    total = sum(USCC_CHARS.index(text[i]) * USCC_WEIGHTS[i] for i in range(17))
    expect = USCC_CHARS[(31 - total % 31) % 31]
    if text[17] != expect:
        return False, f"校验位不匹配：期望 {expect}，实际 {text[17]}"
    return True, "ok"


def _norm_tax_no(value: Any) -> str:
    try:
        return normalize_buyer_tax_no(str(value or ""))
    except TypeError:  # pragma: no cover - str() 之后不会触发
        return "".join(str(value or "").split()).upper()


def _first(row: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return ""


def _iter_rows(payload: Any, depth: int = 0) -> tuple[list[Mapping[str, Any]], bool]:
    """在返回体里找客户行列表；返回 ``(行, 是否找到可识别结构)``。"""
    if depth > 3:
        return [], False
    if isinstance(payload, list):
        rows = [item for item in payload if isinstance(item, Mapping)]
        return rows, bool(rows) or payload == []
    if not isinstance(payload, Mapping):
        return [], False
    for key in _LIST_KEYS:
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, list):
            return [item for item in value if isinstance(item, Mapping)], True
        if isinstance(value, Mapping):
            rows, shaped = _iter_rows(value, depth + 1)
            if shaped:
                return rows, True
    return [], False


def normalize_customers(payload: Mapping[str, Any]) -> tuple[list[dict[str, str]], bool, int]:
    """把 CLI 返回归一成 ``{customer_id, buyer_name, buyer_tax_no}``。

    ``(customers, shaped, row_count)``：``shaped`` 表示认出了列表结构，``row_count`` 是原始行数。
    只有名称与税号都拿得到的行才算"客户事实"，缺字段的行丢弃；
    「有行但一行都归一不出来」属返回体缺字段（``LM-4003``），不是"查无此客户"。
    """
    rows, shaped = _iter_rows(payload)
    customers: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in rows:
        name = _first(row, _NAME_KEYS)
        tax_no = _norm_tax_no(_first(row, _TAX_KEYS))
        if not name or not tax_no:
            continue
        customer_id = _first(row, _ID_KEYS) or tax_no
        key = f"{customer_id}|{tax_no}"
        if key in seen:
            continue
        seen.add(key)
        customers.append(
            {"customer_id": customer_id, "buyer_name": name, "buyer_tax_no": tax_no}
        )
    return customers, shaped, len(rows)


@dataclass
class LemonInvoiceTools:
    """只读工具集合；``call`` 返回结构化结果，不抛业务异常。"""

    cli: LemonCli
    tax_rate: Decimal = Decimal("0.06")
    confirm_enabled: bool = False

    # --- 工具声明 -----------------------------------------------------------

    def specs(self) -> list[dict[str, Any]]:
        return copy.deepcopy(list(TOOL_SPECS))

    def health(self) -> Mapping[str, Any]:
        issues = self.cli.config.readiness()
        return {
            "ok": not issues,
            "mode": "real",
            "provider": PROVIDER,
            "issues": issues,
            "launcher_path": self.cli.config.launcher_path,
            "runtime_dir": self.cli.config.runtime_dir,
            "workspace_dir": self.cli.config.workspace_dir,
            "cache_dir": self.cli.config.cache_dir,
            "api_key_ref": self.cli.config.api_key_ref,
            "throttle_seconds": self.cli.config.throttle_seconds,
            "cache_ttl_seconds": self.cli.config.cache_ttl_seconds,
            "timeout_seconds": self.cli.config.timeout_seconds,
            "confirm_enabled": self.confirm_enabled,
        }

    # --- 真提交（只有接口与开关）--------------------------------------------

    def confirm_invoice(self, *, task_file: str) -> Mapping[str, Any]:
        """真提交开票：S4 **不实现**，只提供接口与开关。

        ``lemon.allow_confirm`` 默认 false → ``LM-4006``；
        即使被打开，也仍是 ``LEMON_CONFIRM_NOT_IMPLEMENTED``——这一步必须用户在场单独做。
        """
        if not self.confirm_enabled:
            raise AppError(
                "LM-4006",
                "真提交开票已禁用（lemon.allow_confirm=false，默认禁用）：S4 只提供只读工具，"
                "草稿后必须由授权确认人在场再开启",
                doc_ref="§3.5",
            )
        raise AppError(
            "LEMON_CONFIRM_NOT_IMPLEMENTED",
            f"真提交开票尚未接入（S4 范围只读）：拒绝提交 task_file={task_file!r}",
            doc_ref="§3.5",
        )

    # --- 工具入口 -----------------------------------------------------------

    def call(self, name: str, arguments: Mapping[str, Any]) -> ToolResult:
        try:
            if name == "search_customer":
                return self._search_customer(arguments)
            if name == "get_customer":
                return self._get_customer(arguments)
            if name == "quote_invoice":
                return self._quote_invoice(arguments)
        except LemonCliError as exc:
            return ToolResult(name=name, ok=False, payload={"provider": PROVIDER, **exc.as_payload()})
        except AppError as exc:
            return ToolResult(
                name=name,
                ok=False,
                payload={"ok": False, "provider": PROVIDER, "error_code": exc.code, "error": exc.message},
            )
        return ToolResult(
            name=name,
            ok=False,
            payload={
                "ok": False,
                "provider": PROVIDER,
                "error_code": "LEMON_UNKNOWN_TOOL",
                "error": f"未知工具：{name}",
            },
        )

    # --- 工具实现 -----------------------------------------------------------

    def _search_customer(self, arguments: Mapping[str, Any]) -> ToolResult:
        query = str(arguments.get("query") or "").strip()
        if not query:
            return self._bad_args("search_customer", "缺少 query")
        payload = self.cli.run_json(
            ["issue-search-enterprise", "--query", query],
            cache_key=f"search:{query}",
        )
        customers, shaped, row_count = normalize_customers(payload)
        if not shaped:
            raise LemonCliError(
                "LM-4003",
                "柠檬云返回体缺字段：issue-search-enterprise 未给出可识别的客户列表"
                f"（顶层字段：{','.join(sorted(payload)[:8]) or '空'}）",
            )
        if row_count and not customers:
            raise LemonCliError(
                "LM-4003",
                f"柠檬云返回体缺字段：{row_count} 条客户行都缺少名称或税号，无法作为客户事实使用",
            )
        return ToolResult(
            name="search_customer",
            ok=True,
            payload={
                "ok": True,
                "provider": PROVIDER,
                "customers": customers,
                "matched": len(customers),
            },
        )

    def _get_customer(self, arguments: Mapping[str, Any]) -> ToolResult:
        customer_id = str(arguments.get("customer_id") or "").strip()
        if not customer_id:
            return self._bad_args("get_customer", "缺少 customer_id")
        fact = self._lookup_customer(customer_id)
        if fact is None:
            return ToolResult(
                name="get_customer",
                ok=False,
                payload={
                    "ok": False,
                    "provider": PROVIDER,
                    "error_code": "LEMON_CUSTOMER_NOT_FOUND",
                    "error": f"客户不存在：{customer_id}（5 分钟缓存与税号检索均未命中，请先用 search_customer）",
                },
            )
        valid, message = check_uscc(fact["buyer_tax_no"])
        if not valid:
            return ToolResult(
                name="get_customer",
                ok=False,
                payload={
                    "ok": False,
                    "provider": PROVIDER,
                    "error_code": "LEMON_TAX_NO_INVALID",
                    "error": f"税号未通过 GB 32100 校验：{message}",
                    "customer": dict(fact),
                    "tax_no_valid": False,
                },
            )
        return ToolResult(
            name="get_customer",
            ok=True,
            payload={"ok": True, "provider": PROVIDER, "customer": dict(fact), "tax_no_valid": True},
        )

    def _quote_invoice(self, arguments: Mapping[str, Any]) -> ToolResult:
        customer_id = str(arguments.get("customer_id") or "").strip()
        if not customer_id:
            return self._bad_args("quote_invoice", "缺少 customer_id")
        invoice_type = str(arguments.get("invoice_type") or "").strip()
        if invoice_type not in INVOICE_TYPES:
            return self._bad_args(
                "quote_invoice", f"invoice_type 只支持 {' / '.join(INVOICE_TYPES)}，收到 {invoice_type!r}"
            )

        fact = self._lookup_customer(customer_id)
        if fact is None:
            return ToolResult(
                name="quote_invoice",
                ok=False,
                payload={
                    "ok": False,
                    "provider": PROVIDER,
                    "error_code": "LEMON_CUSTOMER_NOT_FOUND",
                    "error": f"客户不存在：{customer_id}（5 分钟缓存与税号检索均未命中，请先用 search_customer）",
                },
            )
        valid, message = check_uscc(fact["buyer_tax_no"])
        if not valid:
            return ToolResult(
                name="quote_invoice",
                ok=False,
                payload={
                    "ok": False,
                    "provider": PROVIDER,
                    "error_code": "LEMON_TAX_NO_INVALID",
                    "error": f"税号未通过 GB 32100 校验：{message}",
                    "customer": dict(fact),
                },
            )
        try:
            amount_with_tax = yuan_to_cent(arguments.get("amount_yuan"))
        except AmountError as exc:
            return ToolResult(
                name="quote_invoice",
                ok=False,
                payload={
                    "ok": False,
                    "provider": PROVIDER,
                    "error_code": "LEMON_AMOUNT_INVALID",
                    "error": str(exc),
                },
            )

        # 硬约束：价税分离只由代码算，CLI 与模型给的税额一律不采信
        net, tax = split_amount(amount_with_tax, self.tax_rate)
        item_name = str(arguments.get("item_name") or "").strip() or "服务费"
        seed = json.dumps(
            {
                "customer_id": fact["customer_id"],
                "buyer_tax_no": fact["buyer_tax_no"],
                "amount_with_tax": amount_with_tax,
                "invoice_type": invoice_type,
                "rate": str(self.tax_rate),
                "item_name": item_name,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        quote_id = QUOTE_PREFIX + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        return ToolResult(
            name="quote_invoice",
            ok=True,
            payload={
                "ok": True,
                "provider": PROVIDER,
                "quote_id": quote_id,
                "customer": dict(fact),
                "invoice_type": invoice_type,
                "item_name": item_name,
                "amount_with_tax": amount_with_tax,
                "amount_total": net,
                "tax_total": tax,
                "tax_rate": float(self.tax_rate),
                "tax_no_valid": True,
                "source": "customer_from_lemon_cli+amount_by_code",
            },
        )

    # --- 辅助 ---------------------------------------------------------------

    def _lookup_customer(self, customer_id: str) -> dict[str, str] | None:
        """按 ID 找客户事实：先查 5 分钟缓存，再把形如税号的 ID 送回 CLI 检索一次。"""
        target = _norm_tax_no(customer_id)
        for payload in self.cli.cached_payloads("search:"):
            for fact in normalize_customers(payload)[0]:
                if fact["customer_id"] == customer_id or _norm_tax_no(fact["buyer_tax_no"]) == target:
                    return fact
        if not _looks_like_uscc(customer_id):
            return None
        payload = self.cli.run_json(
            ["issue-search-enterprise", "--query", customer_id],
            cache_key=f"search:{customer_id}",
        )
        for fact in normalize_customers(payload)[0]:
            if fact["customer_id"] == customer_id or _norm_tax_no(fact["buyer_tax_no"]) == target:
                return fact
        return None

    @staticmethod
    def _bad_args(tool: str, message: str) -> ToolResult:
        return ToolResult(
            name=tool,
            ok=False,
            payload={
                "ok": False,
                "provider": PROVIDER,
                "error_code": "LEMON_ARGS_INVALID",
                "error": f"{tool} 参数不合法：{message}",
            },
        )


def _looks_like_uscc(value: str) -> bool:
    text = "".join(str(value or "").split()).upper()
    return len(text) == 18 and all(char in USCC_CHARS for char in text)


def build_invoice_tools(settings: Any, provider: Any) -> Any:
    """按配置装配只读工具：默认 stub，``lemon.mode=real`` 才走真 CLI。"""
    from app.adapters.invoice_tools_stub import StubInvoiceTools

    tax_rate = settings.tax_rate_for("服务费")
    if getattr(settings, "lemon_mode", "stub") != "real":
        return StubInvoiceTools(tax_rate=tax_rate)
    cli = LemonCli(
        LemonCliConfig(
            launcher_path=settings.lemon_launcher_path,
            runtime_dir=settings.lemon_runtime_dir,
            workspace_dir=settings.lemon_workspace_dir,
            cache_dir=settings.lemon_cache_dir,
            api_key_ref=settings.lemon_api_key_ref,
            target_version=settings.lemon_target_version,
            throttle_seconds=settings.lemon_throttle_seconds,
            cache_ttl_seconds=settings.lemon_cache_ttl_seconds,
            timeout_seconds=settings.lemon_timeout_seconds,
        ),
        provider=provider,
    )
    return LemonInvoiceTools(
        cli=cli, tax_rate=tax_rate, confirm_enabled=settings.lemon_allow_confirm
    )
