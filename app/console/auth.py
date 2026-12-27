"""口令、会话与失败退避（只用标准库）。

三件事，刻意做成可注入 ``now`` 的小对象，便于单测控制时间：

1. ``OneTimeToken``：启动时生成、只打印在控制台；兑换成功即作废（一次性）；
2. ``SessionStore``：随机 sid + HMAC 签名，值形如 ``<sid>.<sig>``，
   服务端保存到期时间并滑动续期；签名不符即拒，不依赖客户端可信；
3. ``LoginThrottle``：按来源 IP 记失败次数，指数退避（0.5s 起翻倍，上限 30s），
   退避期内直接 429 + ``Retry-After``，不进入口令比较。

安全约定：
- 口令与 cookie 值**只**出现在 HTTP 响应头与浏览器，不进日志（日志只记 IP 与次数）；
- cookie 带 ``HttpOnly`` + ``SameSite=Strict``，只绑回环，故不加 ``Secure``
  （``http://127.0.0.1`` 加 Secure 会让浏览器直接丢弃 cookie）。

输入宽容度：终端复制口令常带首尾空格/换行/制表符/全角空格，或手输时大小写不一致。
``normalize_token`` 统一做 NFKC + 去空白 + 去零宽字符 + 去包裹引号，比较时忽略大小写；
这些都不改变合法口令（ASCII base64url）的取值，只把"粘贴不精确"从失败改成成功。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import secrets
import threading
import time
import unicodedata
from typing import Callable

COOKIE_NAME = "invoice_console_session"
TOKEN_MIN_BYTES = 24
_ZERO_WIDTH = {ord(ch): None for ch in "\u200b\u200c\u200d\u200e\u200f\ufeff"}
_QUOTE_PAIRS = {'"': '"', "'": "'", "“": "”", "‘": "’"}


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def normalize_token(value: str | None) -> str:
    """把用户输入的口令规范成可比较的形式；非字符串一律视为空。"""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", value).translate(_ZERO_WIDTH)
    text = text.strip()
    if len(text) >= 2 and _QUOTE_PAIRS.get(text[0]) == text[-1]:
        text = text[1:-1]
    return text.strip()


class OneTimeToken:
    """一次性口令：兑换成功即作废；失败不消耗（否则误输一次就得重启）。

    输入先过 ``normalize_token`` 并忽略大小写：终端粘贴带首尾空白、或手输时
    大小写不一致，都不该让本机看板登不进去。合法口令是 ``token_urlsafe`` 生成的
    ASCII 串，忽略大小写后仍有约 170 bit 熵，配合按 IP 的指数退避足够。
    """

    def __init__(self, value: str | None = None) -> None:
        value = normalize_token(value) or secrets.token_urlsafe(TOKEN_MIN_BYTES)
        if len(value) < 8:
            raise ValueError("一次性口令至少 8 个字符")
        self._value = value
        self._used = False
        self._lock = threading.Lock()

    @property
    def value(self) -> str:
        return self._value

    @property
    def used(self) -> bool:
        return self._used

    def _compare(self, text: str) -> bool:
        if not text.isascii():
            return False
        return hmac.compare_digest(text.casefold(), self._value.casefold())

    def matches(self, candidate: str | None) -> bool:
        """只判断候选是否等于本进程口令，不消耗它（用于区分「已失效」与「口令不对」）。"""
        return self._compare(normalize_token(candidate))

    def redeem(self, candidate: str | None) -> bool:
        text = normalize_token(candidate)
        with self._lock:
            if self._used:
                return False
            if self._compare(text):
                self._used = True
                return True
            return False


class SessionStore:
    """服务端会话表：cookie 只带不透明 sid + HMAC 签名，权限判定全在服务端。"""

    def __init__(
        self,
        *,
        secret: bytes | None = None,
        ttl_seconds: int = 12 * 3600,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("会话有效期必须为正")
        self._secret = secret or secrets.token_bytes(32)
        self._ttl = ttl_seconds
        self._now = now
        self._sessions: dict[str, float] = {}
        self._lock = threading.Lock()

    def _sign(self, sid: str) -> str:
        digest = hmac.new(self._secret, sid.encode("ascii"), hashlib.sha256).digest()
        return _b64url(digest)

    def issue(self) -> str:
        sid = secrets.token_urlsafe(32)
        with self._lock:
            self._prune()
            self._sessions[sid] = self._now() + self._ttl
        return f"{sid}.{self._sign(sid)}"

    def validate(self, cookie_value: str | None) -> bool:
        parsed = self._parse(cookie_value)
        if parsed is None:
            return False
        sid, signature = parsed
        if not hmac.compare_digest(signature, self._sign(sid)):
            return False
        with self._lock:
            self._prune()
            deadline = self._sessions.get(sid)
            if deadline is None or deadline <= self._now():
                return False
            self._sessions[sid] = self._now() + self._ttl      # 滑动续期
            return True

    def revoke(self, cookie_value: str | None) -> None:
        parsed = self._parse(cookie_value)
        if parsed is None:
            return
        with self._lock:
            self._sessions.pop(parsed[0], None)

    def revoke_all(self) -> None:
        with self._lock:
            self._sessions.clear()

    @staticmethod
    def _parse(cookie_value: str | None) -> tuple[str, str] | None:
        if not isinstance(cookie_value, str) or "." not in cookie_value:
            return None
        sid, _, signature = cookie_value.rpartition(".")
        if not sid or not signature:
            return None
        return sid, signature

    def _prune(self) -> None:
        now = self._now()
        expired = [sid for sid, deadline in self._sessions.items() if deadline <= now]
        for sid in expired:
            self._sessions.pop(sid, None)


class LoginThrottle:
    """按 IP 的指数退避：连续失败 → 下一次允许时间后移；成功即清零。"""

    def __init__(
        self,
        *,
        now: Callable[[], float] = time.monotonic,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        reset_after: float = 300.0,
    ) -> None:
        if base_delay < 0 or max_delay < base_delay:
            raise ValueError("退避参数非法")
        self._now = now
        self._base = base_delay
        self._max = max_delay
        self._reset_after = reset_after
        self._state: dict[str, dict[str, float]] = {}
        self._lock = threading.Lock()

    def retry_after(self, key: str) -> int:
        """返回还需等待的秒数；0 表示可以立刻尝试。"""
        with self._lock:
            state = self._state.get(key)
            if state is None:
                return 0
            remaining = state["next_at"] - self._now()
            return max(0, math.ceil(remaining))

    def record_failure(self, key: str) -> int:
        """记一次失败并返回本次退避秒数。"""
        with self._lock:
            now = self._now()
            state = self._state.get(key)
            if state is None or now - state["last"] > self._reset_after:
                failures = 1
            else:
                failures = int(state["failures"]) + 1
            delay = min(self._base * (2 ** min(failures - 1, 16)), self._max)
            self._state[key] = {"failures": failures, "last": now, "next_at": now + delay}
            return max(0, math.ceil(delay))

    def record_success(self, key: str) -> None:
        with self._lock:
            self._state.pop(key, None)

    def failures(self, key: str) -> int:
        with self._lock:
            state = self._state.get(key)
            return 0 if state is None else int(state["failures"])


def session_cookie(value: str, *, max_age: int) -> str:
    return (
        f"{COOKIE_NAME}={value}; Path=/; Max-Age={max_age}; "
        "HttpOnly; SameSite=Strict"
    )


def clear_cookie() -> str:
    return f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
