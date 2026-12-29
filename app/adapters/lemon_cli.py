"""柠檬云官方开票 CLI 的进程调用封装（S4，只读）。

调用形态沿用 ``legacy-baseline`` 的 ``invoice-mcp/lemoncli_mcp.py``：官方 CLI 自己拼 REST
（``openapi.nmy.cn/api/v1/skill``），本模块只负责进程调用、节流、缓存与错误归一，不自己发 HTTP。

    <launcher> run --workspace <ws> --cache-dir <cache> --target-version <v>
                --runtime-dir <runtime> -- <子命令> ... --api-key <key>

S4 只接只读子命令；``draft`` / ``confirm`` 这类**写**子命令不在本模块，见
``app/adapters/lemon_write_cli.py``（那边的失败语义是「提交了没有」，与只读侧的抛异常不同）。

五条硬约束（旧代码踩过的坑，逐条落在这里）：

1. **超时绝不当成功**：``TimeoutExpired`` 一律抛 ``LM-4001``，不返回半截 stdout，
   也不把「没结果」解释成「已处理」；
2. **42902 是限流不是业务失败**：单独 ``LM-4004``，不自动立刻重试（官方要求等 60 秒）；
3. **节流**：两次调用之间至少 ``throttle_seconds``（默认 3 秒），并把整个调用串行化
   （官方 CLI 共用一个 workspace）；
4. **缓存**：查询结果缓存 ``cache_ttl_seconds``（默认 300 秒），key 含子命令与参数，
   不跨子命令复用；
5. **API Key 只从 ``*_ref`` 取**，只进 argv；stdout/stderr 里若回显 Key，进错误文本前擦成 ``***``。
"""

from __future__ import annotations

import copy
import json
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from app.errors import AppError

RATE_LIMIT_MARKERS = ("42902", "42901", "重复请求", "请求过于频繁", "限流")
NETWORK_MARKERS = (
    "connection refused",
    "connection reset",
    "connection timed out",
    "timed out",
    "timeout",
    "getaddrinfo",
    "temporarily unavailable",
    "网络",
    "连接失败",
    "无法连接",
)

AUTO_RETRY_MAX_ATTEMPTS = 2

#: 错误码 → 重试策略。``auto_retry`` 只给「重试无害且大概率瞬时」的失败：
#: 进程启动/网络抖动重试一次；超时与限流**不自动重试**，由调用方按 ``retry_after_seconds`` 再来。
ERROR_POLICY: dict[str, dict[str, Any]] = {
    "LM-4001": {
        "name": "CLI 调用超时",
        "retryable": True,
        "auto_retry": False,
        "retry_after_seconds": 30,
        "hint": "超时＝没拿到结果，绝不能当成功；只读调用可在 30 秒后重试一次",
    },
    "LM-4002": {
        "name": "CLI 非零退出",
        "retryable": False,
        "auto_retry": False,
        "retry_after_seconds": 0,
        "hint": "先看 stderr 与 launcher/runtime 路径，不要盲目重试",
    },
    "LM-4003": {
        "name": "CLI 返回体不可用",
        "retryable": False,
        "auto_retry": False,
        "retry_after_seconds": 0,
        "hint": "返回不是 JSON 或缺关键字段；按 stderr/返回体排查官方 CLI 版本",
    },
    "LM-4004": {
        "name": "柠檬云限流（42902）",
        "retryable": True,
        "auto_retry": False,
        "retry_after_seconds": 60,
        "hint": "限流不是开票失败；等 60 秒再试，重试期间同一内容会命中 5 分钟防重复",
    },
    "LM-4005": {
        "name": "CLI 配置未就绪",
        "retryable": False,
        "auto_retry": False,
        "retry_after_seconds": 0,
        "hint": "检查 lemon.* 路径、api_key_ref 与凭据注入；补齐前不要重试",
    },
    "LM-4006": {
        "name": "真提交开票已禁用",
        "retryable": False,
        "auto_retry": False,
        "retry_after_seconds": 0,
        "hint": "S4 只做只读工具；真提交需用户在场单独开启（lemon.allow_confirm）",
    },
    "LM-4007": {
        "name": "CLI 进程启动/网络失败",
        "retryable": True,
        "auto_retry": True,
        "retry_after_seconds": 3,
        "hint": "瞬时故障，已自动重试一次；仍失败按 stderr 排查网络与运行时",
    },
}


class SecretProviderLike(Protocol):
    def get(self, ref: str) -> str: ...


class LemonCliError(AppError):
    """CLI 调用失败：错误码固定归入 §3.5 的 ``LM-4xxx`` 族，并带重试策略。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retry_after_seconds: int | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        policy = ERROR_POLICY[code]
        super().__init__(code, message, doc_ref="§3.5", detail=dict(detail or {}))
        self.retryable = bool(policy["retryable"])
        self.auto_retry = bool(policy["auto_retry"])
        self.retry_after_seconds = (
            int(policy["retry_after_seconds"]) if retry_after_seconds is None else int(retry_after_seconds)
        )
        self.policy_name = str(policy["name"])

    def as_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error_code": self.code,
            "error": self.message,
            "retryable": self.retryable,
            "retry_after_seconds": self.retry_after_seconds,
            **dict(self.detail),
        }


def error_policy_table() -> dict[str, dict[str, Any]]:
    """给 ``lemon-health`` 与文档用的错误码表（只读副本）。"""
    return copy.deepcopy(ERROR_POLICY)


@dataclass(frozen=True)
class LemonCliConfig:
    launcher_path: str
    runtime_dir: str
    workspace_dir: str
    cache_dir: str
    api_key_ref: str
    target_version: str = "0.1.10"
    throttle_seconds: float = 3.0
    cache_ttl_seconds: int = 300
    timeout_seconds: int = 120

    def readiness(self) -> list[str]:
        """本地就绪检查（不发网络）：返回未就绪项，空列表表示可用。"""
        issues: list[str] = []
        if not self.launcher_path:
            issues.append("lemon.launcher_path 未配置")
        elif not Path(self.launcher_path).is_file():
            issues.append(f"launcher 不存在：{self.launcher_path}")
        if not self.runtime_dir:
            issues.append("lemon.runtime_dir 未配置")
        elif not Path(self.runtime_dir).is_dir():
            issues.append(f"runtime 目录不存在：{self.runtime_dir}")
        for name, value in (
            ("lemon.workspace_dir", self.workspace_dir),
            ("lemon.cache_dir", self.cache_dir),
        ):
            if not value:
                issues.append(f"{name} 未配置")
        if not self.api_key_ref:
            issues.append("lemon.api_key_ref 未配置")
        if not self.target_version:
            issues.append("lemon.target_version 未配置")
        return issues


def parse_stdout_json(stdout: str) -> Mapping[str, Any] | None:
    """官方 CLI 有时直接给 JSON，有时前面混着提示文字；取第一段完整 JSON 对象。"""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, Mapping):
        return value

    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    candidate = json.loads(text[start : index + 1])
                except json.JSONDecodeError:
                    return None
                return candidate if isinstance(candidate, Mapping) else None
    return None


def _tail(text: str, limit: int = 200) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _scrub(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


class LemonCli:
    """一次装配、多线程共用的 CLI 客户端（节流 + 串行 + 缓存 + 重试）。"""

    def __init__(
        self,
        config: LemonCliConfig,
        *,
        provider: SecretProviderLike | None,
        spawn: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self._provider = provider
        self._spawn = spawn or subprocess.run
        self._sleep = sleep or time.sleep
        self._monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._last_call_at: float | None = None
        self._cache: dict[str, tuple[float, Mapping[str, Any]]] = {}

    # --- 对外 ---------------------------------------------------------------

    def api_key(self) -> str:
        if self._provider is None:
            raise LemonCliError(
                "LM-4005",
                "柠檬云 API Key 未解析：没有可用的凭据通道（开发态加 --allow-env-secrets）",
            )
        try:
            return self._provider.get(self.config.api_key_ref)
        except AppError as exc:
            raise LemonCliError("LM-4005", f"柠檬云 API Key 未解析：{exc.message}") from exc

    def run_json(
        self,
        args: Sequence[str],
        *,
        timeout_seconds: int | None = None,
        cache_key: str | None = None,
    ) -> Mapping[str, Any]:
        """跑一条只读子命令并返回 JSON；失败一律抛 ``LemonCliError``。"""
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        payload = self._run_with_retry(list(args), timeout_seconds)
        self._cache_put(cache_key, payload)
        return payload

    def cached_payloads(self, prefix: str) -> list[Mapping[str, Any]]:
        """取未过期缓存（``get_customer`` 按 ID 回查 search 结果时用）。"""
        now = self._monotonic()
        result: list[Mapping[str, Any]] = []
        for key, (expires_at, value) in list(self._cache.items()):
            if not key.startswith(prefix):
                continue
            if now >= expires_at:
                self._cache.pop(key, None)
                continue
            result.append(copy.deepcopy(value))
        return result

    # --- 内部 ---------------------------------------------------------------

    def _cache_get(self, key: str | None) -> Mapping[str, Any] | None:
        if not key or self.config.cache_ttl_seconds <= 0:
            return None
        item = self._cache.get(key)
        if item is None:
            return None
        expires_at, value = item
        if self._monotonic() >= expires_at:
            self._cache.pop(key, None)
            return None
        return copy.deepcopy(value)

    def _cache_put(self, key: str | None, payload: Mapping[str, Any]) -> None:
        if not key or self.config.cache_ttl_seconds <= 0:
            return
        self._cache[key] = (self._monotonic() + self.config.cache_ttl_seconds, copy.deepcopy(payload))

    def _run_with_retry(self, args: list[str], timeout_seconds: int | None) -> Mapping[str, Any]:
        attempt = 0
        while True:
            attempt += 1
            try:
                return self._run_once(args, timeout_seconds)
            except LemonCliError as exc:
                if exc.auto_retry and attempt < AUTO_RETRY_MAX_ATTEMPTS:
                    self._sleep(float(exc.retry_after_seconds))
                    continue
                raise

    def _run_once(self, args: list[str], timeout_seconds: int | None) -> Mapping[str, Any]:
        issues = self.config.readiness()
        if issues:
            raise LemonCliError("LM-4005", "柠檬云 CLI 未就绪：" + "；".join(issues))
        for path in (self.config.workspace_dir, self.config.cache_dir):
            try:
                Path(path).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise LemonCliError(
                    "LM-4005", f"柠檬云工作目录不可用：{path}（{type(exc).__name__}: {exc}）"
                ) from exc

        subcommand = args[0] if args else "?"
        timeout = int(timeout_seconds or self.config.timeout_seconds)
        key = self.api_key()
        command = self._build_command(args, key)

        with self._lock:
            self._throttle()
            try:
                completed = self._spawn(
                    command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                # 关键：超时没有结果，绝不返回半截 stdout、绝不标记成功
                raise LemonCliError(
                    "LM-4001",
                    f"柠檬云 CLI 调用超时（{timeout}s，子命令 {subcommand}）：未取得结果，不得视为成功",
                    detail={"subcommand": subcommand, "timeout_seconds": timeout},
                )
            except OSError as exc:
                raise LemonCliError(
                    "LM-4007",
                    f"柠檬云 CLI 进程启动失败（子命令 {subcommand}）：{type(exc).__name__}: "
                    f"{_scrub(str(exc), key)}",
                    detail={"subcommand": subcommand},
                )
            finally:
                self._last_call_at = self._monotonic()

        stdout = _scrub(getattr(completed, "stdout", "") or "", key)
        stderr = _scrub(getattr(completed, "stderr", "") or "", key)
        returncode = int(getattr(completed, "returncode", -1))

        if self._is_rate_limited(stdout, stderr):
            raise LemonCliError(
                "LM-4004",
                "柠檬云接口限流（42902 重复请求过于频繁），这不是开票失败："
                f"请等 {ERROR_POLICY['LM-4004']['retry_after_seconds']} 秒再试（子命令 {subcommand}）",
                detail={"subcommand": subcommand, "exit_code": returncode},
            )

        if returncode != 0:
            if self._looks_like_network_failure(stdout, stderr):
                raise LemonCliError(
                    "LM-4007",
                    f"柠檬云 CLI 网络失败（子命令 {subcommand}，退出码 {returncode}）："
                    f"{_tail(stderr) or _tail(stdout) or '无输出'}",
                    detail={"subcommand": subcommand, "exit_code": returncode},
                )
            raise LemonCliError(
                "LM-4002",
                f"柠檬云 CLI 非零退出（子命令 {subcommand}，退出码 {returncode}）："
                f"{_tail(stderr) or _tail(stdout) or '无输出'}",
                detail={"subcommand": subcommand, "exit_code": returncode},
            )

        payload = parse_stdout_json(stdout)
        if payload is None:
            raise LemonCliError(
                "LM-4003",
                f"柠檬云 CLI 返回体不是 JSON（子命令 {subcommand}）：{_tail(stdout) or '空输出'}",
                detail={"subcommand": subcommand, "exit_code": returncode},
            )
        return payload

    def _build_command(self, args: Sequence[str], key: str) -> list[str]:
        config = self.config
        # Windows 下 launcher 是 .exe，直接按字符串传给 subprocess 即可（不经过 shell）
        return [
            config.launcher_path,
            "run",
            "--workspace",
            config.workspace_dir,
            "--cache-dir",
            config.cache_dir,
            "--target-version",
            config.target_version,
            "--runtime-dir",
            config.runtime_dir,
            "--",
            *args,
            "--api-key",
            key,
        ]

    def _throttle(self) -> None:
        if self.config.throttle_seconds <= 0 or self._last_call_at is None:
            return
        gap = self._monotonic() - self._last_call_at
        wait = self.config.throttle_seconds - gap
        if wait > 0:
            self._sleep(wait)

    @staticmethod
    def _is_rate_limited(*texts: str) -> bool:
        for text in texts:
            blob = str(text or "")
            if any(marker in blob for marker in RATE_LIMIT_MARKERS):
                return True
        return False

    @staticmethod
    def _looks_like_network_failure(*texts: str) -> bool:
        for text in texts:
            blob = str(text or "").lower()
            if any(marker in blob for marker in NETWORK_MARKERS):
                return True
        return False
