"""脱敏：一份实现，全系统共用（§3.6.1「一处实现」）。

只做三件事，宁可多盖也不漏：

1. 敏感键整体替换为 ``***``（api_key / token / cookie / 密码 / 验证码 …）；
2. 明显可识别个人或凭据的自由文本替换（手机号、身份证号、URL 查询串）；
3. 截断：单串、列表长度、嵌套深度设上限，避免把整份原始报文灌进库或日志。

注意：购方名称、税号属于发票内容，允许入任务表（脱敏后的展示由上层负责），
本模块不把它们抹掉，否则对账时无从核对。
"""

from __future__ import annotations

import re
from typing import Any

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

_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")
_ID_CARD_RE = re.compile(r"(?<!\d)(\d{6})(\d{8})(\d{3}[\dXx])(?!\d)")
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


def _norm_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _mask_text(text: str) -> str:
    text = _URL_QUERY_RE.sub(r"\1?<redacted>", text)
    text = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{MASK}", text)
    text = _BEARER_RE.sub(lambda m: f"{m.group(1)}{MASK}", text)
    text = _PHONE_RE.sub(lambda m: m.group(1)[:3] + "****" + m.group(1)[-4:], text)
    text = _ID_CARD_RE.sub(lambda m: m.group(1) + "********" + m.group(3), text)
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
