"""备份加密：AES-256-GCM（配置写死 ``backup.encrypt = aes-256-gcm``）。

- 密钥只从 ``SecretProvider`` 按 ``storage.backup.key_ref`` 取，**不落明文、不进日志**；
- 32 字节密钥由密钥材料做一次 SHA-256 得到（允许运维直接放 hex / base64 / 随机串）；
- 文件格式：``MAGIC | nonce(12) | ciphertext+tag``，AAD 用 MAGIC，防止版本混用；
- 缺少 ``cryptography`` 时直接 ``BACKUP_CRYPTO_UNAVAILABLE`` 失败，**不提供明文回落**。
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

from app.errors import AppError

MAGIC = b"INVBK1\n"
NONCE_BYTES = 12

CRYPTO_UNAVAILABLE_RULE = "BACKUP_CRYPTO_UNAVAILABLE"


class BackupCryptoError(Exception):
    """解密 / 校验失败（密钥不对、文件损坏、格式不识别）。"""


def _aesgcm_cls() -> Any:
    try:  # 延迟导入：没有装 cryptography 时给出明确失败，而不是悄悄降级
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception as exc:  # pragma: no cover - 依赖缺失只在部署环境出现
        raise AppError(
            CRYPTO_UNAVAILABLE_RULE,
            "备份加密依赖 cryptography 未安装：pip install -r requirements.txt",
            doc_ref="§4.2.3",
        ) from exc
    return AESGCM


def key_from_secret(secret: str) -> bytes:
    """把 Key Vault/DPAPI 里取出的密钥材料收敛成固定 32 字节。"""
    if not secret:
        raise AppError("CFG-5001", "备份密钥为空：拒绝生成未加密备份", doc_ref="§3.4")
    return hashlib.sha256(secret.encode("utf-8")).digest()


def seal(key: bytes, plaintext: bytes, *, nonce: bytes | None = None) -> bytes:
    nonce = nonce or os.urandom(NONCE_BYTES)
    if len(nonce) != NONCE_BYTES:
        raise ValueError("AES-GCM nonce 必须是 12 字节")
    blob = _aesgcm_cls()(key).encrypt(nonce, plaintext, MAGIC)
    return MAGIC + nonce + blob


def unseal(key: bytes, payload: bytes) -> bytes:
    if not payload.startswith(MAGIC):
        raise BackupCryptoError("备份文件头不识别（不是 INVBK1 容器）")
    body = payload[len(MAGIC) :]
    if len(body) <= NONCE_BYTES:
        raise BackupCryptoError("备份文件不完整：缺少 nonce 或密文")
    nonce, ciphertext = body[:NONCE_BYTES], body[NONCE_BYTES:]
    try:
        return _aesgcm_cls()(key).decrypt(nonce, ciphertext, MAGIC)
    except Exception as exc:
        raise BackupCryptoError("备份解密失败：密钥不匹配或文件损坏") from exc
