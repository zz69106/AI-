"""凭据外置（§3.4 规则：所有密钥、cookie、Secret 一律 ``*_ref`` 引用）。

契约只允许配置里出现引用名，因此代码里唯一的取值通道是 ``SecretProvider``：

- ``DpapiSecretProvider``（生产默认）：读本机凭据库 ``secrets/secrets.json``，
  Windows 用 DPAPI 解密（绑定当前 Windows 用户），非 Windows 降级为
  本机密钥文件 + AES-256-GCM（见 ``app/security/secret_store.py``）；
- ``EnvSecretProvider``：仅开发/测试用，``ref`` → 环境变量 ``INVOICE_SECRET_<REF>``。

生产模式（未显式 ``allow_env``）不允许回落到环境变量，避免"以为在用 DPAPI，其实读的是明文环境变量"。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Protocol

from app.errors import AppError
from app.security.secret_store import SecretStore

ENV_PREFIX = "INVOICE_SECRET_"


class SecretProvider(Protocol):
    def get(self, ref: str) -> str: ...


def env_name(ref: str) -> str:
    return ENV_PREFIX + re.sub(r"[^0-9A-Za-z]+", "_", ref).upper()


class EnvSecretProvider:
    """开发/测试专用；生产禁用（见 ``resolve_provider``）。"""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self._env = dict(os.environ if env is None else env)

    def get(self, ref: str) -> str:
        name = env_name(ref)
        value = self._env.get(name)
        if not value:
            raise AppError(
                "CFG-5001",
                f"凭据引用 {ref!r} 未解析：环境变量 {name} 不存在",
                doc_ref="§3.4",
            )
        return value


class DpapiSecretProvider:
    """本机凭据库取值：Windows DPAPI；非 Windows 降级为本机密钥 + AES-256-GCM。

    构造不读盘（启动装配阶段不因"还没配置"就失败），真正取值时才校验库文件；
    取不到时给的是"运行配置向导"的人话，而不是一串十六进制。
    """

    def __init__(
        self,
        store: SecretStore | None = None,
        *,
        path: str | Path | None = None,
    ) -> None:
        self.store = store or SecretStore(path)

    def get(self, ref: str) -> str:
        return self.store.get(ref)

    def describe(self) -> dict[str, Any]:
        return self.store.describe()


def resolve_provider(*, allow_env: bool) -> SecretProvider:
    """返回取值通道：``allow_env`` 时用环境变量（仅开发/测试），否则读本机凭据库。

    显式 ``allow_env`` 优先于平台判断：Windows 本机联调 S1 长连接时也需要用环境变量
    临时注入机器人 Secret；生产模式不传 ``allow_env``，一律走 DPAPI 凭据库。
    """
    if allow_env:
        return EnvSecretProvider()
    return DpapiSecretProvider()
