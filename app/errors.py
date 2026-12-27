"""错误与异常：全系统只有一个异常类型，必须带 §3.5 的错误码或稳定规则 ID。"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    """带错误码的失败。

    ``code`` 用 §3.5 的错误码（``CFG-5002`` / ``ARCH-4002`` …）；
    契约表未定义的实现层不变量用大写规则 ID（``ORG_SELLER_UNBOUND``），不虚构 ``*-xxxx`` 码。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        doc_ref: str | None = None,
        exit_code: int = 1,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.doc_ref = doc_ref
        self.exit_code = exit_code
        self.detail = detail or {}
        super().__init__(f"[{code}] {message}" + (f"（{doc_ref}）" if doc_ref else ""))


class Rejected(Exception):
    """入站拒收（M1 层）：携带拒收原因，落台账而不进业务层。"""

    def __init__(self, code: str, message: str, *, doc_ref: str | None = None) -> None:
        self.code = code
        self.message = message
        self.doc_ref = doc_ref
        super().__init__(f"[{code}] {message}")
