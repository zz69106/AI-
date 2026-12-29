"""脱敏：一份实现，全系统共用（§3.6.1「一处实现」）。

本模块有两类用途，互不替代，都放在这里是为了「打码只写一次」：

1. **送模型前的可还原脱敏**（:class:`RedactionSession`）：税号 → ``[[TAXNO_n]]``、
   购方名称 → ``[[BUYER_n]]``；占位符与原文的映射只存在于本次请求内存里，
   不落库、不进日志，工具参数执行前还原。
2. **落库 / 打日志用的不可逆打码**：:func:`redact` 处理整个报文（敏感键整体替换为
   ``***``、手机号/身份证/URL 查询串/``key=value`` 里的凭据、超长截断）；
   :func:`mask_sensitive` 只处理一小段自由文本（「最近消息」这类展示缓存）。

注意：购方名称、税号属于发票内容，允许入任务表（脱敏后的展示由上层负责），
:func:`redact` 不把它们抹掉，否则对账时无从核对——那部分由 :class:`RedactionSession` 负责。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

_TAX_NO_RE = re.compile(r"(?<![0-9A-Z])[0-9A-Z]{15,20}(?![0-9A-Z])")
#: 中国大陆手机号（11 位，1 开头）；前后不允许再接数字，避免从更长串里截一段。
_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
#: 身份证：18 位（末位可为 X）或旧的 15 位；前后不允许再接字母数字。
_ID_CARD_RE = re.compile(r"(?<![0-9A-Za-z])(?:\d{17}[\dXx]|\d{15})(?![0-9A-Za-z])")
#: 同上，但把前 6 位 / 中间 8 位 / 后 3 位分组，便于保留首尾打码。
_ID_CARD_GROUP_RE = re.compile(r"(?<!\d)(\d{6})(\d{8})(\d{3}[\dXx])(?!\d)")
_BUYER_RE = re.compile(
    r"([给为]?)([\u4e00-\u9fa5A-Za-z0-9（）()·]{2,40}?"
    r"(?:有限责任公司|有限公司|公司|商行|事务所|中心|合作社|个体工商户))"
)

MASK = "***"

# 键名归一化后命中的敏感键（故意不包含裸 ``code``：invoiceCode / result_code 不是凭据）
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "cookie",
        "cookies",
        "set_cookie",
        "password",
        "passwd",
        "pwd",
        "authorization",
        "sign",
        "signature",
        "sms_code",
        "verify_code",
        "verification_code",
        "captcha",
    }
)

_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#]*", re.IGNORECASE)
# 自由文本里的 key=value / key: value（CLI stderr 常见）
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|token|secret|password|passwd|cookie|authorization)"
    r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[0-9a-z._\-]+")

MAX_STRING = 300
MAX_ITEMS = 50
MAX_DEPTH = 6


def _mask_middle(value: str, head: int, tail: int) -> str:
    """保留首尾、中间打星号；长度不足时整串打码。"""
    if len(value) <= head + tail:
        return "*" * len(value)
    return value[:head] + "*" * (len(value) - head - tail) + value[-tail:]


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _mask_text(text: str) -> str:
    text = _URL_QUERY_RE.sub(r"\1?<redacted>", text)
    text = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)}{MASK}", text)
    text = _PHONE_RE.sub(lambda m: m.group(1)[:3] + "****" + m.group(1)[-4:], text)
    text = _ID_CARD_GROUP_RE.sub(lambda m: m.group(1) + "********" + m.group(3), text)
    if len(text) > MAX_STRING:
        text = text[:MAX_STRING] + "…（已截断）"
    return text


def redact(value: Any, *, _depth: int = 0) -> Any:
    """返回可直接落库 / 打日志的脱敏副本；不修改入参。"""
    if _depth > MAX_DEPTH:
        return "<max-depth>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if _norm_key(key) in _SENSITIVE_KEYS:
                result[str(key)] = MASK
            else:
                result[str(key)] = redact(item, _depth=_depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        items = list(value)
        head = [redact(item, _depth=_depth + 1) for item in items[:MAX_ITEMS]]
        if len(items) > MAX_ITEMS:
            head.append(f"<truncated {len(items) - MAX_ITEMS} items>")
        return head
    if isinstance(value, str):
        return _mask_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _mask_text(str(value))


def mask_sensitive(text: str) -> str:
    """把疑似税号 / 手机号 / 身份证打码（用于「最近消息」这类展示缓存）。

    与 :class:`RedactionSession` 的区别：这里**不保留可还原映射**，只做不可逆打码，
    因此可以安全落库；顺序上先处理身份证（18 位数字也可能命中税号规则），再手机号、
    最后税号，避免同一段被重复打码成不可读的星号串。
    """
    if not isinstance(text, str) or not text:
        return text
    result = _ID_CARD_RE.sub(lambda m: _mask_middle(m.group(0), 4, 4), text)
    result = _PHONE_RE.sub(lambda m: _mask_middle(m.group(1), 3, 4), result)
    result = _TAX_NO_RE.sub(lambda m: _mask_middle(m.group(0), 4, 4), result)
    return result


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
