"""单位登录密码的本机加密存储（DPAPI 优先，非 Windows 降级到本机密钥文件）。

为什么会出现在这里：单位库里要直接看到税号 / 手机号 / 密码（用户明确要求），
但密码**不能明文入库**。做法是：

1. Windows：调用 ``crypt32`` 的 ``CryptProtectData`` / ``CryptUnprotectData``
   （DPAPI，绑定当前 Windows 用户，``CRYPTPROTECT_UI_FORBIDDEN``，无弹窗）；
   同一台机器换个 Windows 用户也解不开，这是刻意的；
2. 非 Windows（开发/测试/Linux 部署）：DPAPI 不存在，**不崩溃**，降级为
   "本机密钥文件 + AES-256-GCM"——密钥文件与运行库同目录（默认
   ``var/console-secret.key``，0600），密文只能在本机用这个文件解开；
   ``describe()`` 会返回明确的降级提示，看板页面原样展示；
3. 密文带算法前缀（``dpapi:v1:`` / ``localkey:v1:``），换方案或损坏时能报出
   "解不开"而不是静默显示空串。

**绝不**记录明文：本模块不写日志；调用方只把 ``encrypt/decrypt`` 的结果放进
HTTP 响应或数据库，审计里只写"修改了密码"这类事件。
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import os
import secrets
import tempfile
import threading
from pathlib import Path

from app.errors import AppError

DPAPI_PREFIX = "dpapi:v1:"
LOCAL_PREFIX = "localkey:v1:"
MASK = "••••••"
DEFAULT_KEY_NAME = "console-secret.key"
_KEY_BYTES = 32
_NONCE_BYTES = 12
#: 用途命名空间：同时作为 AES-GCM 的 AAD 与 DPAPI 的额外熵。
#: 不同用途（单位库密码 / 部署凭据库）必须用不同命名空间，密文不可互换。
DEFAULT_NAMESPACE = b"invoice-console/org-password/v1"
_DPAPI_ENTROPY = DEFAULT_NAMESPACE
#: CRYPTPROTECT_UI_FORBIDDEN：后台服务不允许弹任何 UI。
_CRYPTPROTECT_UI_FORBIDDEN = 0x1

_KEY_LOCK = threading.Lock()

DECRYPT_FAILED_MESSAGE = (
    "密码解密失败：密文与当前机器/当前 Windows 用户不匹配，或本机密钥文件已损坏。"
    "请点「编辑」重新保存一次密码；不要删除 var/console-secret.key（非 Windows 降级方案）。"
)


def mask_password(value: str | None) -> str:
    """界面默认展示用：有密码就打码，没密码返回空串（由调用方决定文案）。"""
    return MASK if str(value or "") else ""


def dpapi_available() -> bool:
    """DPAPI 只在 Windows 上存在；其它平台一律走本机密钥文件。"""
    return os.name == "nt"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob_from_bytes(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    return blob, buffer


def _dpapi_protect(plaintext: bytes, entropy_bytes: bytes = _DPAPI_ENTROPY) -> bytes:  # pragma: no cover - 仅在 Windows 执行
    from ctypes import wintypes

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    data_in, _keep_in = _blob_from_bytes(plaintext)
    entropy, _keep_entropy = _blob_from_bytes(entropy_bytes)
    data_out = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(data_in),
        None,
        ctypes.byref(entropy),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(data_out),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(data_out.pbData, data_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))


def _dpapi_unprotect(ciphertext: bytes, entropy_bytes: bytes = _DPAPI_ENTROPY) -> bytes:  # pragma: no cover - 仅在 Windows 执行
    from ctypes import wintypes

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    data_in, _keep_in = _blob_from_bytes(ciphertext)
    entropy, _keep_entropy = _blob_from_bytes(entropy_bytes)
    data_out = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(data_in),
        None,
        ctypes.byref(entropy),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(data_out),
    )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(data_out.pbData, data_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(data_out.pbData, ctypes.c_void_p))


class SecretCipher:
    """单位密码的加密/解密。

    ``backend`` 默认按平台选择（Windows=dpapi，其它=localkey）；测试可以显式指定，
    用来覆盖"非 Windows 降级"和"未知前缀/损坏密文"这两类路径。
    """

    def __init__(
        self,
        *,
        key_path: Path | str,
        backend: str | None = None,
        namespace: str | bytes = DEFAULT_NAMESPACE,
    ) -> None:
        self.key_path = Path(key_path)
        self.backend = backend or ("dpapi" if dpapi_available() else "localkey")
        self.namespace = namespace.encode("utf-8") if isinstance(namespace, str) else bytes(namespace)
        if self.backend not in ("dpapi", "localkey"):
            raise ValueError(f"未知的密码加密后端：{self.backend!r}")

    # --- 对外 ---------------------------------------------------------------

    def describe(self) -> dict[str, object]:
        """给看板展示的加密方案说明（不含任何密文/明文）。"""
        if self.backend == "dpapi":
            note = (
                "密码使用 Windows DPAPI 加密（绑定当前 Windows 用户），库里只存密文；"
                "换机器或换 Windows 用户会解不开。"
            )
        else:
            note = (
                "当前系统不是 Windows，DPAPI 不可用：已降级为本机密钥文件加密（AES-256-GCM）。"
                f"密钥文件：{self.key_path}；密文只能在本机用该文件解密，请勿删除或外发。"
            )
        return {
            "backend": self.backend,
            "dpapi": self.backend == "dpapi",
            "key_path": str(self.key_path) if self.backend != "dpapi" else "",
            "note": note,
        }

    def encrypt(self, plaintext: str) -> str:
        text = str(plaintext or "")
        if not text:
            raise AppError("ORG_PASSWORD_EMPTY", "密码为空，不生成密文", exit_code=2)
        if self.backend == "dpapi":
            if not dpapi_available():
                raise AppError(
                    "ORG_SECRET_BACKEND_UNAVAILABLE",
                    "DPAPI 只能在 Windows 上使用：当前系统不是 Windows，请改用本机密钥方案",
                    exit_code=2,
                )
            try:
                sealed = _dpapi_protect(text.encode("utf-8"), self.namespace)
            except OSError as exc:
                raise AppError(
                    "ORG_PASSWORD_ENCRYPT_FAILED",
                    f"DPAPI 加密失败：{exc}",
                    doc_ref="单位库",
                ) from exc
            return DPAPI_PREFIX + base64.urlsafe_b64encode(sealed).decode("ascii")

        key = self._load_or_create_key()
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = secrets.token_bytes(_NONCE_BYTES)
        sealed = AESGCM(key).encrypt(nonce, text.encode("utf-8"), self.namespace)
        return LOCAL_PREFIX + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, token: str) -> str:
        raw = str(token or "")
        if not raw:
            raise AppError("ORG_PASSWORD_EMPTY", "该单位还没有保存密码", doc_ref="单位库")
        if raw.startswith(DPAPI_PREFIX):
            if not dpapi_available():
                raise AppError(
                    "ORG_PASSWORD_DECRYPT_FAILED",
                    "这段密码是 Windows DPAPI 密文，当前系统不是 Windows，无法解密。",
                    doc_ref="单位库",
                )
            try:
                sealed = base64.urlsafe_b64decode(raw[len(DPAPI_PREFIX):].encode("ascii"))
                return _dpapi_unprotect(sealed, self.namespace).decode("utf-8")
            except (OSError, ValueError, binascii.Error, UnicodeDecodeError) as exc:
                raise AppError(
                    "ORG_PASSWORD_DECRYPT_FAILED", DECRYPT_FAILED_MESSAGE, doc_ref="单位库"
                ) from exc
        if raw.startswith(LOCAL_PREFIX):
            try:
                packed = base64.urlsafe_b64decode(raw[len(LOCAL_PREFIX):].encode("ascii"))
            except (binascii.Error, ValueError) as exc:
                raise AppError(
                    "ORG_PASSWORD_DECRYPT_FAILED", DECRYPT_FAILED_MESSAGE, doc_ref="单位库"
                ) from exc
            if len(packed) <= _NONCE_BYTES:
                raise AppError(
                    "ORG_PASSWORD_DECRYPT_FAILED", DECRYPT_FAILED_MESSAGE, doc_ref="单位库"
                )
            key = self._read_key()
            if key is None:
                raise AppError(
                    "ORG_PASSWORD_DECRYPT_FAILED",
                    f"密码解密失败：本机密钥文件不存在或不可读（{self.key_path}）。",
                    doc_ref="单位库",
                )
            from cryptography.exceptions import InvalidTag
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            nonce, sealed = packed[:_NONCE_BYTES], packed[_NONCE_BYTES:]
            try:
                return AESGCM(key).decrypt(nonce, sealed, self.namespace).decode("utf-8")
            except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
                raise AppError(
                    "ORG_PASSWORD_DECRYPT_FAILED", DECRYPT_FAILED_MESSAGE, doc_ref="单位库"
                ) from exc
        raise AppError(
            "ORG_PASSWORD_FORMAT_UNKNOWN",
            "密码密文格式无法识别（既不是 DPAPI 也不是本机密钥方案），请重新保存密码。",
            doc_ref="单位库",
        )

    # --- 本机密钥文件 -------------------------------------------------------

    def _read_key(self) -> bytes | None:
        try:
            text = self.key_path.read_text(encoding="ascii").strip()
        except OSError:
            return None
        try:
            key = bytes.fromhex(text)
        except ValueError:
            return None
        return key if len(key) == _KEY_BYTES else None

    def _load_or_create_key(self) -> bytes:
        key = self._read_key()
        if key is not None:
            return key
        with _KEY_LOCK:
            key = self._read_key()
            if key is not None:
                return key
            key = secrets.token_bytes(_KEY_BYTES)
            self._write_key(key.hex() + "\n")
            return key

    def _write_key(self, text: str) -> None:
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(prefix=self.key_path.name + ".", dir=str(self.key_path.parent))
        tmp = Path(raw_tmp)
        try:
            with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.key_path)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
