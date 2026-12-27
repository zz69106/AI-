"""M2 对外端口（Protocol）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol


@dataclass(frozen=True)
class QuoteResult:
    quote_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)


class LemonPort(Protocol):
    """M3 适配层：只做翻译与限流，不做业务判断（§2.3）。"""

    def health(self) -> Mapping[str, Any]: ...

    def quote(self, request: Mapping[str, Any]) -> QuoteResult: ...

    def draft(self, request: Mapping[str, Any]) -> str: ...


class AuthPort(Protocol):
    """M4：只暴露登录态结论，不暴露 cookie 与码值（§3.3）。"""

    def snapshot(self) -> Mapping[str, Any]: ...

    def require_valid(self) -> None: ...
