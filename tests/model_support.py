"""S2 单测用的模型桩：所有响应都是脚本化的，不访问网络。"""

from __future__ import annotations

import json
import re
from collections import deque
from typing import Any, Mapping, Sequence

from app.adapters.model_client import ModelResponse, ToolCall

_AMOUNT_RE = re.compile(r"([0-9]+(?:\.[0-9]{1,2})?)\s*元")


def tool_call(name: str, arguments: Mapping[str, Any], *, call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=json.dumps(arguments, ensure_ascii=False))


def response(content: str = "", tool_calls: Sequence[ToolCall] = ()) -> ModelResponse:
    return ModelResponse(
        content=content,
        tool_calls=tuple(tool_calls),
        finish_reason="tool_calls" if tool_calls else "stop",
    )


def final_json(**payload: Any) -> ModelResponse:
    return response(json.dumps(payload, ensure_ascii=False))


class ScriptedModel:
    """按顺序吐出预设响应；元素为 ``ModelResponse`` 或异常实例。"""

    def __init__(self, responses: Sequence[ModelResponse | Exception]) -> None:
        self._responses = deque(responses)
        self.calls: list[list[Mapping[str, Any]]] = []

    def chat(self, messages, tools) -> ModelResponse:
        self.calls.append([dict(item) for item in messages])
        if not self._responses:
            raise AssertionError("ScriptedModel 响应已耗尽")
        item = self._responses.popleft()
        if isinstance(item, Exception):
            raise item
        return item


class DefaultTestModel:
    """既有 S0/S1 用例的默认桩：有金额就走查客户 + 建单，没金额就闲聊。

    它只存在于测试侧，**不是**生产车道判据；生产车道只看模型是否发起 tool call。
    """

    def __init__(self) -> None:
        self.calls: list[list[Mapping[str, Any]]] = []

    def chat(self, messages, tools) -> ModelResponse:
        self.calls.append([dict(item) for item in messages])
        user_text = next(
            (str(item.get("content") or "") for item in messages if item.get("role") == "user"),
            "",
        )
        amount_match = _AMOUNT_RE.search(user_text)
        tool_messages = [item for item in messages if item.get("role") == "tool"]

        if not tool_messages:
            if amount_match is None:
                return response("（测试模型）这是一条闲聊，不调用开票工具。")
            return response(
                tool_calls=(
                    tool_call("search_customer", {"query": "杭州测试贸易有限公司"}),
                )
            )

        customer_id = ""
        for item in reversed(tool_messages):
            try:
                payload = json.loads(str(item.get("content") or "{}"))
            except json.JSONDecodeError:
                continue
            customers = payload.get("customers")
            if isinstance(customers, list) and customers:
                customer_id = str(customers[0].get("customer_id") or "")
                break
            customer = payload.get("customer")
            if isinstance(customer, Mapping):
                customer_id = str(customer.get("customer_id") or "")
                break

        payload: dict[str, Any] = {
            "action": "create_invoice",
            "customer_id": customer_id,
            "amount_yuan": amount_match.group(1) if amount_match else "",
            "invoice_type": "数电专票" if "专票" in user_text else "数电普票",
            "item_name": "服务费",
        }
        return response(json.dumps(payload, ensure_ascii=False))
