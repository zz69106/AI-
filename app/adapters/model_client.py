"""OpenAI 兼容模型客户端（DeepSeek）。

约束：

- API Key 只从 ``SecretProvider`` 按 ``api_key_ref`` 取，不进配置、不进日志、不进异常文本；
- 只走 ``/chat/completions`` 非流式接口（企微被动回复本来就只有一条最终消息）；
- 传输失败原样抛出 ``ModelTransportError``，由上层原样转述，不做「服务繁忙，请稍后重试」式美化。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

from app.config.secrets import SecretProvider
from app.errors import AppError


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def parsed_arguments(self) -> Mapping[str, Any]:
        try:
            value = json.loads(self.arguments or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"工具参数不是合法 JSON：{self.arguments!r}") from exc
        if not isinstance(value, Mapping):
            raise ValueError(f"工具参数必须是 JSON 对象：{self.arguments!r}")
        return value


@dataclass(frozen=True)
class ModelResponse:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"
    usage: Mapping[str, Any] | None = None
    raw: Mapping[str, Any] | None = None


class ModelTransportError(Exception):
    """模型传输/协议失败；``str(exc)`` 即需要原样转述的文本。"""


class ModelClient(Protocol):
    def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ModelResponse: ...


def _completion_url(endpoint: str) -> str:
    text = (endpoint or "").strip().rstrip("/")
    if not text:
        raise AppError("CFG-5002", "配置缺少 model.endpoint", doc_ref="§3.4")
    if text.endswith("/chat/completions"):
        return text
    return text + "/chat/completions"


def _scrub(text: str, secret: str) -> str:
    """错误原文里若意外带出 Key，只做值替换，不改写其它内容。"""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


class DeepSeekClient:
    """DeepSeek 的 OpenAI 兼容接口（也可指向任何兼容网关）。"""

    def __init__(
        self,
        *,
        endpoint: str,
        model_name: str,
        api_key_ref: str,
        provider: SecretProvider | None,
        timeout_ms: int = 30000,
    ) -> None:
        self.endpoint = endpoint
        self.model_name = model_name
        self.api_key_ref = api_key_ref
        self.provider = provider
        self.timeout_seconds = max(1.0, timeout_ms / 1000.0)

    def _api_key(self) -> str:
        if not self.api_key_ref:
            raise AppError("CFG-5002", "配置缺少 model.api_key_ref（只写引用名）", doc_ref="§3.4")
        if self.provider is None:
            raise AppError(
                "CFG-5001",
                f"无法解析模型凭据引用 {self.api_key_ref!r}：没有可用的 SecretProvider"
                "（开发态请加 --allow-env-secrets）",
                doc_ref="§3.4",
            )
        return self.provider.get(self.api_key_ref)

    def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ModelResponse:
        api_key = self._api_key()
        body: dict[str, Any] = {
            "model": self.model_name,
            "messages": list(messages),
            "temperature": 0,
            "stream": False,
        }
        if tools:
            body["tools"] = list(tools)
            body["tool_choice"] = "auto"

        request = urllib.request.Request(
            _completion_url(self.endpoint),
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as response:
                raw_text = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise ModelTransportError(_scrub(f"HTTP {exc.code}: {detail}", api_key)) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
            raise ModelTransportError(_scrub(f"{type(exc).__name__}: {exc}", api_key)) from exc

        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ModelTransportError(_scrub(f"模型响应不是合法 JSON：{raw_text[:500]}", api_key)) from exc
        if not isinstance(payload, Mapping):
            raise ModelTransportError(_scrub(f"模型响应结构错误：{raw_text[:500]}", api_key))

        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelTransportError(_scrub(f"模型响应缺少 choices：{raw_text[:500]}", api_key))
        choice = choices[0]
        if not isinstance(choice, Mapping):
            raise ModelTransportError(_scrub(f"模型响应 choices[0] 结构错误：{raw_text[:500]}", api_key))
        message = choice.get("message")
        if not isinstance(message, Mapping):
            raise ModelTransportError(_scrub(f"模型响应缺少 message：{raw_text[:500]}", api_key))

        tool_calls: list[ToolCall] = []
        raw_tool_calls = message.get("tool_calls") or []
        if not isinstance(raw_tool_calls, list):
            raise ModelTransportError(_scrub(f"模型响应 tool_calls 结构错误：{raw_text[:500]}", api_key))
        for index, raw_call in enumerate(raw_tool_calls):
            if not isinstance(raw_call, Mapping):
                raise ModelTransportError(_scrub(f"模型响应 tool_calls[{index}] 结构错误：{raw_text[:500]}", api_key))
            function = raw_call.get("function")
            if not isinstance(function, Mapping):
                raise ModelTransportError(_scrub(f"模型响应 tool_calls[{index}].function 结构错误：{raw_text[:500]}", api_key))
            name = str(function.get("name") or "")
            arguments = function.get("arguments")
            if isinstance(arguments, Mapping):
                arguments = json.dumps(arguments, ensure_ascii=False)
            tool_calls.append(
                ToolCall(
                    id=str(raw_call.get("id") or f"call_{index + 1}"),
                    name=name,
                    arguments=str(arguments if arguments is not None else "{}"),
                )
            )

        content = message.get("content")
        if content is None:
            content = ""
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)

        return ModelResponse(
            content=content,
            tool_calls=tuple(tool_calls),
            finish_reason=str(choice.get("finish_reason") or ""),
            usage=payload.get("usage") if isinstance(payload.get("usage"), Mapping) else None,
            raw=payload,
        )
