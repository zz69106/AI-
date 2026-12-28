"""部署凭据库：``*_ref`` → 密文，一份 ``secrets.json``（DPAPI，非 Windows 降级 AES-256-GCM）。

配置契约只允许出现引用名（``wecom.secret`` / ``model.api_key`` / ``lemon.api_key`` …），
真值必须外置。这个模块就是「外置」的落地：

- 落盘位置：``<data>/secrets/secrets.json``（可用 ``INVOICE_SECRET_STORE`` 覆盖）；
- 加密：Windows 走 DPAPI（绑定当前 Windows 用户，换机器/换用户解不开），
  其它系统降级为本机密钥文件 ``secrets.key`` + AES-256-GCM（开发/测试/非 Windows 部署）；
- 命名空间：``invoice/secret-store/v1``，与单位库密码（``invoice-console/org-password/v1``）
  的密文**不可互换**；
- 原子写：临时文件 + ``os.replace``，权限 0600，断电不会留下半个 JSON；
- 不记录明文：本模块不写日志，异常信息里只有 ``ref`` 与文件路径。

为什么不把密文塞进 ``config.json``：配置文件会被备份、发给服务商排障、进签名校验；
凭据一旦混进去，脱敏成本远高于多一个文件。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from app.errors import AppError
from app.security.local_secret import SecretCipher

STORE_ENV = "INVOICE_SECRET_STORE"
STORE_SCHEMA = "secrets/1"
FILE_NAME = "secrets.json"
KEY_NAME = "secrets.key"
#: 与单位库密码的命名空间分开：密文互换会解密失败，而不是"看起来能用"。
NAMESPACE = "invoice/secret-store/v1"

STORE_MISSING_MESSAGE = (
    "本机凭据库还不存在：{path}\n"
    "  首次使用请先运行配置向导（安装目录里的 bin\\setup-config.cmd），把企业 ID、"
    "机器人 Secret、模型 Key、柠檬云 Key 填进去；向导会生成这个文件。"
)
STORE_BROKEN_MESSAGE = (
    "本机凭据库无法读取：{path}\n"
    "  文件可能被手工改坏，或从别的机器/别的 Windows 用户拷过来（DPAPI 密文换个用户就解不开）。\n"
    "  处理办法：删掉它，重新运行配置向导；文件里只有密文，删掉不会丢配置。"
)


def default_store_path() -> Path:
    """默认凭据库路径：环境变量 > Windows 用户目录 > 当前目录下的 var/。"""
    override = os.environ.get(STORE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "AIInvoice" / "data" / "secrets" / FILE_NAME
    return Path.cwd() / "var" / "secrets" / FILE_NAME


class SecretStore:
    """一个文件即一个库；``entries`` 里只放密文。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        cipher: SecretCipher | None = None,
        key_path: str | Path | None = None,
        backend: str | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else default_store_path()
        self.cipher = cipher or SecretCipher(
            key_path=Path(key_path) if key_path is not None else self.path.with_name(KEY_NAME),
            backend=backend,
            namespace=NAMESPACE,
        )

    # --- 只读 ---------------------------------------------------------------

    def exists(self) -> bool:
        return self.path.is_file()

    @property
    def backend(self) -> str:
        return self.cipher.backend

    def describe(self) -> dict[str, Any]:
        """给看板/自检展示的说明，不含任何密文或明文。"""
        if self.backend == "dpapi":
            note = (
                "凭据使用 Windows DPAPI 加密（绑定当前 Windows 用户），库文件里只有密文；"
                "换机器或换 Windows 用户会解不开。"
            )
        else:
            note = (
                "当前系统不是 Windows，DPAPI 不可用：已降级为本机密钥文件加密（AES-256-GCM）。"
                f"密钥文件：{self.cipher.key_path}；请勿删除或外发。"
            )
        return {
            "path": str(self.path),
            "exists": self.exists(),
            "backend": self.backend,
            "scope": "当前 Windows 用户" if self.backend == "dpapi" else "本机（密钥文件）",
            "note": note,
            "refs": self.refs(),
        }

    def refs(self) -> list[str]:
        try:
            return sorted(self._read().keys())
        except AppError:
            return []

    def get(self, ref: str) -> str:
        entries = self._read()
        token = entries.get(ref)
        if not token:
            raise AppError(
                "CFG-5001",
                f"凭据引用 {ref!r} 在本机凭据库里没有值（{self.path}）：请运行配置向导补填这一项",
                doc_ref="§3.4",
            )
        try:
            return self.cipher.decrypt(str(token))
        except AppError as exc:
            raise AppError(
                "CFG-5001",
                f"凭据引用 {ref!r} 解不开：{exc.message}\n"
                f"  多半是换过 Windows 用户或换过机器（密文绑定当前用户）；请重新运行配置向导。"
                f"（库文件：{self.path}）",
                doc_ref="§3.4",
            ) from exc

    # --- 写入 ---------------------------------------------------------------

    def set(self, ref: str, value: str) -> None:
        text = str(value or "")
        if not text.strip():
            raise AppError("CFG-5001", f"凭据 {ref!r} 不能为空，未写入", doc_ref="§3.4")
        entries = self._read_for_write()
        entries[ref] = self.cipher.encrypt(text)
        self._write(entries)

    def set_many(self, values: dict[str, str]) -> None:
        entries = self._read_for_write()
        for ref, value in values.items():
            text = str(value or "")
            if not text.strip():
                raise AppError("CFG-5001", f"凭据 {ref!r} 不能为空，未写入", doc_ref="§3.4")
            entries[ref] = self.cipher.encrypt(text)
        self._write(entries)

    def delete(self, ref: str) -> bool:
        entries = self._read_for_write()
        if ref not in entries:
            return False
        del entries[ref]
        self._write(entries)
        return True

    # --- 文件读写 -----------------------------------------------------------

    def _read_for_write(self) -> dict[str, str]:
        """首次写入时库文件还不存在：返回空表，由 ``_write`` 创建。"""
        if not self.exists():
            return {}
        return self._read()

    def _read(self) -> dict[str, str]:
        if not self.exists():
            raise AppError("CFG-5001", STORE_MISSING_MESSAGE.format(path=self.path), doc_ref="§3.4")
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise AppError("CFG-5001", STORE_BROKEN_MESSAGE.format(path=self.path), doc_ref="§3.4")
        entries = document.get("entries") if isinstance(document, dict) else None
        if not isinstance(entries, dict):
            raise AppError("CFG-5001", STORE_BROKEN_MESSAGE.format(path=self.path), doc_ref="§3.4")
        return {str(k): str(v) for k, v in entries.items()}

    def _write(self, entries: dict[str, str]) -> None:
        document = {"schema": STORE_SCHEMA, "backend": self.backend, "entries": dict(sorted(entries.items()))}
        payload = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(prefix=self.path.name + ".", dir=str(self.path.parent))
        tmp = Path(raw_tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
