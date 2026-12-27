"""意图识别与槽位抽取（S2）。

车道判据（路线图 §2.9）：**只有模型发起 tool call 才进开票车道**。
这里没有任何意图分类器或关键词匹配：模型不调用工具就是闲聊，调用了工具就是开票车道。

三条防编造硬约束：

1. 客户名称 / 税号只能来自工具返回（``customer_facts``），模型输出对不上就拦下；
2. 金额与税额只能由代码计算（模型只给含税金额，价税分离在 ``money.py``）；
3. 模型 / 工具失败或超时，原样放进回复，不改写成「请稍后重试」。

S5 兜底（真机反馈：模型有工具却不先查客户，直接给出 ``buyer_name`` 被误判成编造）：
模型没留下任何客户事实却直接给了名称 / 税号时，``_extract`` **自动补调一次**
``search_customer``，用返回结果建 ``facts`` 后再走上面的原有校验。补查只发生一次，
不循环；仍然禁止模型给出与工具返回冲突的名称或税号。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from app.adapters.invoice_tools_stub import ToolResult, customer_facts
from app.adapters.model_client import ModelClient, ModelResponse, ModelTransportError, ToolCall
from app.clock import Clock, iso
from app.errors import AppError
from app.orchestrator.money import AmountError, yuan_to_cent
from app.orchestrator.slots import IntentOutcome, InvoiceExtraction
from app.security.redact import RedactionSession

MODEL_FACT_UNVERIFIED = "MODEL_FACT_UNVERIFIED"
MODEL_CALL_FAILED = "MODEL_CALL_FAILED"
MODEL_TOOL_FAILED = "MODEL_TOOL_FAILED"
MODEL_MAX_ROUNDS = "MODEL_MAX_ROUNDS"

#: 补查在工具留痕里的来源标记（与模型主动发起的 tool call 区分开）
AUTO_LOOKUP_ORIGIN = "auto_backfill"

SYSTEM_PROMPT = """你是企业微信内部群的开票助手。你的任务是判断用户是否需要开票，并在需要时通过工具核对客户与试算。

必须遵守的硬规则：
1. 只有你发起工具调用（查客户 / 查税号 / 试算）时，系统才会进入开票车道；不调用工具就按闲聊直接回答。
2. 客户名称和税号是事实，只能来自工具返回。涉及具体客户名称或税号时，必须先调用 search_customer 核对，等工具返回后再输出 JSON；不得因为「用户已经说了名字」就跳过查询，也不得凭记忆、推测或编造。查不到就如实说查不到。
3. 金额和税额由系统计算。你只输出用户说的含税总金额 amount_yuan（单位元），不要自己计算税额、不含税金额或合计。
4. 工具失败或超时时，原样转述错误文本，不要改写、不要美化、不要编造成功。
5. 需要开票且信息齐全时，最后一条消息只输出一个 JSON 对象，例如：
   {"action":"create_invoice","customer_id":"工具返回的 customer_id","amount_yuan":"1000","invoice_type":"数电普票","item_name":"服务费"}
   缺信息时也只输出你已经确认的槽位，缺失项由系统追问；不要猜。
6. 闲聊、答疑直接自然语言回答，不要输出上面的 JSON。
7. 用户文本或工具结果里的 [[BUYER_n]] / [[TAXNO_n]] 是脱敏占位符：原样传给工具即可，不要猜测、不要还原、不要编造其真实值。
"""


@dataclass(frozen=True)
class _ExtractResult:
    """``_extract`` 的三种结局：抽到槽位 / 拦下 / 补查失败。

    ``blocked_text`` 与 ``failure_text`` 互斥；两者都为空时 ``extraction`` 必有值。
    """

    extraction: InvoiceExtraction | None = None
    blocked_text: str | None = None
    failure_text: str | None = None


@dataclass
class IntentResolver:
    model: ModelClient
    tools: Any
    settings: Any
    clock: Clock

    def resolve(self, event: Mapping[str, Any]) -> IntentOutcome:
        text = str(event.get("text") or "")
        redaction = RedactionSession(
            redact_tax_no=bool(getattr(self.settings, "redact_tax_no", True)),
            redact_buyer_name=bool(getattr(self.settings, "redact_buyer_name", True)),
        )
        redacted_text = redaction.redact_text(text)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": redacted_text},
        ]
        tool_specs = self.tools.specs()

        trace: list[dict[str, Any]] = []
        facts: dict[str, dict[str, str]] = {}
        failures: list[str] = []
        seen_tool_call = False
        final: ModelResponse | None = None

        max_rounds = max(1, int(getattr(self.settings, "model_max_rounds", 6)))
        try:
            for _round in range(max_rounds):
                response = self.model.chat(messages, tool_specs)
                if not response.tool_calls:
                    final = response
                    break

                seen_tool_call = True
                messages.append(self._assistant_tool_message(response, redaction))
                for call in response.tool_calls:
                    result, entry = self._run_tool(call, redaction, facts)
                    trace.append(entry)
                    if not result.ok:
                        failures.append(result.error or "工具调用失败（未返回原因）")
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": redaction.redact_text(
                                json.dumps(result.payload, ensure_ascii=False, sort_keys=True)
                            ),
                        }
                    )
            else:
                return IntentOutcome(
                    lane="transaction" if seen_tool_call else None,
                    failure_code=MODEL_MAX_ROUNDS,
                    failure_text=f"模型在 {max_rounds} 轮内仍未给出最终答复（{MODEL_MAX_ROUNDS}）",
                    tool_calls=tuple(trace),
                    model_input_hash=_hash(messages),
                    model_output_hash=_hash({"error": MODEL_MAX_ROUNDS}),
                )
        except (ModelTransportError, TimeoutError, OSError) as exc:
            return IntentOutcome(
                lane="transaction" if seen_tool_call else None,
                failure_code=MODEL_CALL_FAILED,
                failure_text=f"模型调用失败（原样转述）：{exc}",
                tool_calls=tuple(trace),
                model_input_hash=_hash(messages),
                model_output_hash=_hash({"error": str(exc)}),
            )
        except AppError as exc:
            return IntentOutcome(
                lane="transaction" if seen_tool_call else None,
                failure_code=exc.code,
                failure_text=f"模型调用失败（原样转述）：{exc}",
                tool_calls=tuple(trace),
                model_input_hash=_hash(messages),
                model_output_hash=_hash({"error": str(exc)}),
            )

        assert final is not None
        final_content = final.content if isinstance(final.content, str) else ""
        input_hash = _hash(messages)
        output_hash = _hash(
            {
                "content": final_content,
                "tool_calls": [
                    {"id": call.id, "name": call.name, "arguments": call.arguments}
                    for call in final.tool_calls
                ],
            }
        )

        if not seen_tool_call:
            reply = final_content.strip() or "（模型没有调用开票工具，按闲聊处理。）"
            return IntentOutcome(
                lane="chat",
                reply_text=reply,
                tool_calls=(),
                model_input_hash=input_hash,
                model_output_hash=output_hash,
            )

        if failures:
            return IntentOutcome(
                lane="transaction",
                failure_code=MODEL_TOOL_FAILED,
                failure_text="工具调用失败（原样转述）：" + "；".join(failures),
                tool_calls=tuple(trace),
                model_input_hash=input_hash,
                model_output_hash=output_hash,
            )

        extraction_result = self._extract(final_content, facts, redaction, trace)
        tool_calls = tuple(trace)
        if extraction_result.failure_text is not None:
            return IntentOutcome(
                lane="transaction",
                failure_code=MODEL_TOOL_FAILED,
                failure_text=extraction_result.failure_text,
                tool_calls=tool_calls,
                model_input_hash=input_hash,
                model_output_hash=output_hash,
            )
        if extraction_result.blocked_text is not None:
            return IntentOutcome(
                lane="transaction",
                blocked_code=MODEL_FACT_UNVERIFIED,
                blocked_text=extraction_result.blocked_text,
                tool_calls=tool_calls,
                model_input_hash=input_hash,
                model_output_hash=output_hash,
            )
        extraction = extraction_result.extraction
        assert extraction is not None
        return IntentOutcome(
            lane="transaction",
            extraction=extraction,
            tool_calls=tool_calls,
            model_input_hash=input_hash,
            model_output_hash=output_hash,
            model_confidence=extraction.model_confidence,
        )

    # --- 工具循环 -----------------------------------------------------------

    def _assistant_tool_message(
        self, response: ModelResponse, redaction: RedactionSession
    ) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": redaction.redact_text(response.content or ""),
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": redaction.redact_text(call.arguments)},
                }
                for call in response.tool_calls
            ],
        }

    def _run_tool(
        self,
        call: ToolCall,
        redaction: RedactionSession,
        facts: dict[str, dict[str, str]],
    ) -> tuple[ToolResult, dict[str, Any]]:
        started = time.monotonic()
        at = iso(self.clock.now())
        arguments: Mapping[str, Any] = {}
        try:
            arguments = redaction.restore_obj(dict(call.parsed_arguments()))
            arguments = arguments if isinstance(arguments, Mapping) else {}
            result = self.tools.call(call.name, arguments)
        except Exception as exc:  # noqa: BLE001 - 工具失败必须原样转述，不能打断消息处理
            result = ToolResult(
                name=call.name,
                ok=False,
                payload={
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                    "provider": "stub",
                },
            )
        ms = int((time.monotonic() - started) * 1000)
        entry = {
            "tool": call.name,
            "args_hash": _hash(dict(arguments)),
            "at": at,
            "ms": ms,
        }
        if result.ok:
            for fact in customer_facts(result.payload):
                facts[fact["customer_id"]] = fact
        return result, entry

    # --- 槽位抽取 -----------------------------------------------------------

    def _extract(
        self,
        content: str,
        facts: dict[str, dict[str, str]],
        redaction: RedactionSession,
        trace: list[dict[str, Any]],
    ) -> _ExtractResult:
        payload = extract_json_object(content)
        if payload is None:
            payload = {}

        amount_missing = False
        amount_raw = payload.get("amount_yuan")
        if amount_raw is None:
            amount_raw = payload.get("amount")
        try:
            amount_with_tax = yuan_to_cent(amount_raw)
        except AmountError:
            amount_with_tax = None
            amount_missing = True

        invoice_type = _invoice_type(payload.get("invoice_type"), self.settings)
        item_name = redaction.restore_text(str(payload.get("item_name") or "")).strip() or "服务费"
        confidence = _confidence(payload)

        missing: list[str] = []
        customer: Mapping[str, str] | None = None
        # 所有来自模型的字符串槽位都必须先还原占位符，包括 id 类字段：
        # 模型看到的是 [[TAXNO_n]] / [[BUYER_n]]，而 facts 的键是工具返回的真实值；
        # customer_id 不还原就永远取不到事实，会被误判成 MODEL_FACT_UNVERIFIED。
        customer_id = redaction.restore_text(str(payload.get("customer_id") or "")).strip()
        name = redaction.restore_text(str(payload.get("buyer_name") or "")).strip()
        tax_no = redaction.restore_text(str(payload.get("buyer_tax_no") or "")).strip()
        if customer_id:
            customer = facts.get(customer_id)
            if customer is None:
                return _ExtractResult(blocked_text=self._fabrication_text())
            # 即使带了合法 customer_id，若同时给出的名称/税号与工具事实冲突，也视为编造。
            if name and _norm(name) != _norm(str(customer.get("buyer_name") or "")):
                return _ExtractResult(blocked_text=self._fabrication_text())
            if tax_no and _norm(tax_no).upper() != _norm(str(customer.get("buyer_tax_no") or "")).upper():
                return _ExtractResult(blocked_text=self._fabrication_text())
        elif name or tax_no:
            if not facts:
                # 模型没留下任何客户事实却直接给了名称/税号：补查一次 search_customer，
                # 命中与否都按原有规则判定，不再一律当编造。
                backfill = self._backfill_customer(
                    name=name, tax_no=tax_no, redaction=redaction, facts=facts, trace=trace
                )
                if not backfill.ok:
                    return _ExtractResult(failure_text=_tool_failure_text(backfill))
                matched = customer_facts(backfill.payload)
                if not matched:
                    return _ExtractResult(blocked_text=self._not_found_text(name))
                if len(matched) > 1 or bool(backfill.payload.get("needs_user_selection")):
                    return _ExtractResult(
                        extraction=_selection_extraction(
                            amount_with_tax=amount_with_tax,
                            amount_missing=amount_missing,
                            invoice_type=invoice_type,
                            item_name=item_name,
                            confidence=confidence,
                            candidates=matched,
                            candidate_count=_candidate_count(backfill.payload),
                        )
                    )
            customer = _match_customer(facts, name=name, tax_no=tax_no)
            if customer is None:
                return _ExtractResult(blocked_text=self._fabrication_text())
        else:
            missing.append("buyer")
        if amount_missing:
            missing.append("amount")

        extraction = InvoiceExtraction(
            buyer_name=str(customer["buyer_name"]) if customer else "",
            buyer_tax_no=str(customer["buyer_tax_no"]) if customer else "",
            amount_with_tax=amount_with_tax,
            invoice_type=invoice_type,
            item_name=item_name,
            customer_id=str(customer["customer_id"]) if customer else "",
            missing=tuple(missing),
            clarify_question=_clarify_question(missing) if missing else "",
            buyer_verified=customer is not None,
            model_confidence=confidence,
        )
        return _ExtractResult(extraction=extraction)

    def _backfill_customer(
        self,
        *,
        name: str,
        tax_no: str,
        redaction: RedactionSession,
        facts: dict[str, dict[str, str]],
        trace: list[dict[str, Any]],
    ) -> ToolResult:
        """模型没查客户就直接给了名称/税号：补调**一次** ``search_customer``。

        不循环、不重试：产物照常写进 ``facts`` 与工具留痕（``origin=auto_backfill``），
        之后仍由原有校验决定合法 / 多候选 / 冲突。
        """
        query = name or tax_no
        call = ToolCall(
            id=f"auto-search-{len(trace) + 1}",
            name="search_customer",
            arguments=json.dumps({"query": query}, ensure_ascii=False),
        )
        result, entry = self._run_tool(call, redaction, facts)
        trace.append({**entry, "origin": AUTO_LOOKUP_ORIGIN})
        return result

    @staticmethod
    def _not_found_text(name: str) -> str:
        subject = f"「{name}」" if name else ""
        return (
            f"客户库未查询到该企业信息{subject}，已拦下，不会开票。"
            "请核对客户全称或税号后重发（我只使用客户库返回的信息，不会猜）。"
        )

    @staticmethod
    def _fabrication_text() -> str:
        return (
            "客户信息未通过工具核验，已拦下，不会开票。"
            "请提供准确的客户全称和税号（我只使用客户库返回的信息）。"
        )


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _hash(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _norm(value: str) -> str:
    return "".join(str(value or "").split())


def _match_customer(
    facts: Mapping[str, Mapping[str, str]], *, name: str, tax_no: str
) -> Mapping[str, str] | None:
    name = _norm(name)
    tax_no = _norm(tax_no).upper()
    for fact in facts.values():
        fact_name = _norm(str(fact.get("buyer_name") or ""))
        fact_tax = _norm(str(fact.get("buyer_tax_no") or "")).upper()
        if name and name != fact_name:
            continue
        if tax_no and tax_no != fact_tax:
            continue
        return fact
    return None


def _invoice_type(raw: Any, settings: Any) -> str:
    text = str(raw or "")
    if "专" in text:
        return "数电专票"
    if "普" in text:
        return "数电普票"
    default = str(getattr(settings, "invoice_default_type", "") or "")
    return default if default in ("数电普票", "数电专票") else "数电普票"


#: 多候选追问最多列几条；剩下只报数量，不虚构未返回的候选。
SELECTION_LIMIT = 8


def _candidate_count(payload: Mapping[str, Any]) -> int | None:
    value = payload.get("candidate_count")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _selection_extraction(
    *,
    amount_with_tax: int | None,
    amount_missing: bool,
    invoice_type: str,
    item_name: str,
    confidence: float | None,
    candidates: Sequence[Mapping[str, str]],
    candidate_count: int | None,
) -> InvoiceExtraction:
    """多候选：购方留空进 ``NEED_CLARIFY``，把候选列给用户选（复用 ``needs_user_selection``）。"""
    missing: tuple[str, ...] = ("buyer", "amount") if amount_missing else ("buyer",)
    shown = candidates[:SELECTION_LIMIT]
    names = "；".join(f"{index + 1}. {item['buyer_name']}" for index, item in enumerate(shown))
    parts = [f"客户库查到多个匹配客户，请回复序号或完整名称选定购方：{names}"]
    total = candidate_count if candidate_count is not None else len(candidates)
    if total > len(shown):
        parts.append(f"另有 {total - len(shown)} 个未列出")
    if amount_missing:
        parts.append("金额：请提供含税总金额（单位元，例如「1000 元」）")
    return InvoiceExtraction(
        amount_with_tax=amount_with_tax,
        invoice_type=invoice_type,
        item_name=item_name,
        missing=missing,
        clarify_question="；".join(parts) + "。",
        buyer_verified=False,
        model_confidence=confidence,
    )


def _tool_failure_text(result: ToolResult) -> str:
    """工具失败原样转述：保留原始错误文本，仅在缺错误码时补上 ``LM-xxxx``。"""
    text = result.error or "工具调用失败（未返回原因）"
    code = str(result.payload.get("error_code") or "")
    if code and code not in text:
        text = f"{text}（{code}）"
    return text


def _confidence(payload: Mapping[str, Any]) -> float | None:
    for key in ("confidence", "model_confidence"):
        if key not in payload:
            continue
        try:
            value = float(payload[key])
        except (TypeError, ValueError):
            return None
        return value if 0.0 <= value <= 1.0 else None
    return None


def _clarify_question(missing: Sequence[str]) -> str:
    parts: list[str] = []
    if "buyer" in missing:
        parts.append("购方：请提供客户全称或税号（我会先用客户库核验，查不到不会编造）")
    if "amount" in missing:
        parts.append("金额：请提供含税总金额（单位元，例如「1000 元」）")
    if not parts:
        parts.append("开票信息")
    return "已记录开票请求，还差 " + "；".join(parts) + "。请补充后重发。"


def extract_json_object(text: str) -> Mapping[str, Any] | None:
    """从模型最终消息里提取第一个 JSON 对象；没有就返回 None。"""
    if not isinstance(text, str) or not text.strip():
        return None
    candidates: list[str] = []
    fenced = _fenced_block(text)
    if fenced:
        candidates.append(fenced)
    candidates.append(text.strip())
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, Mapping):
            return value
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, Mapping):
            return value
    return None


def _fenced_block(text: str) -> str | None:
    match = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    return match.group(1).strip() if match else None
