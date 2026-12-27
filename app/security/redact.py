"""送模型前的脱敏（S2 §3.6.1 的「一处实现」）。

只做两件事：

1. 税号 → ``[[TAXNO_n]]``；
2. 购方名称（公司/商行/事务所等） → ``[[BUYER_n]]``。

占位符与原文的映射只存在于本次请求的内存里，不落库、不进日志。
工具参数在真正执行前会还原；工具结果回灌模型前会再次脱敏。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_TAX_NO_RE = re.compile(r"(?<![0-9A-Z])[0-9A-Z]{15,20}(?![0-9A-Z])")
_BUYER_RE = re.compile(
    r"([给为]?)([\u4e00-\u9fa5A-Za-z0-9（）()·]{2,40}?"
    r"(?:有限责任公司|有限公司|公司|商行|事务所|中心|合作社|个体工商户))"
)


@dataclass
class RedactionSession:
    """一次模型请求内的脱敏会话（可变，但不跨请求复用）。"""

    redact_tax_no: bool = True
    redact_buyer_name: bool = True
    token_to_value: dict[str, str] = field(default_factory=dict)
    _value_to_token: dict[str, str] = field(default_factory=dict)
    _buyer_seq: int = 0
    _tax_seq: int = 0

    def _token_for(self, kind: str, value: str) -> str:
        existing = self._value_to_token.get(value)
        if existing:
            return existing
        if kind == "buyer":
            self._buyer_seq += 1
            token = f"[[BUYER_{self._buyer_seq}]]"
        else:
            self._tax_seq += 1
            token = f"[[TAXNO_{self._tax_seq}]]"
        self._value_to_token[value] = token
        self.token_to_value[token] = value
        return token

    def redact_text(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return text

        result = text
        if self.redact_buyer_name:
            def replace_buyer(match: re.Match[str]) -> str:
                prefix, name = match.group(1), match.group(2)
                return prefix + self._token_for("buyer", name)

            result = _BUYER_RE.sub(replace_buyer, result)
        if self.redact_tax_no:
            result = _TAX_NO_RE.sub(lambda m: self._token_for("tax", m.group(0)), result)
        return result

    def restore_text(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return text
        result = text
        for token, value in self.token_to_value.items():
            result = result.replace(token, value)
        return result

    def restore_obj(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.restore_text(value)
        if isinstance(value, list):
            return [self.restore_obj(item) for item in value]
        if isinstance(value, dict):
            return {key: self.restore_obj(item) for key, item in value.items()}
        return value
