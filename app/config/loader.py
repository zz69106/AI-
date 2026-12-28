"""配置装载：读字节 → 验签 → 契约校验 → 投影 Settings → 解析密钥引用。

顺序刻意固定：**先验签，再解析 JSON**。先解析就意味着一份被改过的配置已经进了解析器与校验器，
虽然不致命，但会把"配置可信"这个前提悄悄放宽。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from contracts.validator import ContractValidationError, validate

from app.config.secrets import SecretProvider
from app.config.signature import load_key_file, parse_key_material, verify_file
from app.config.settings import Settings
from app.errors import AppError

KEY_FILE_ENV = "INVOICE_CONFIG_SIGNING_KEY_FILE"


@dataclass(frozen=True)
class LoadedConfig:
    path: Path
    document: dict[str, Any]
    settings: Settings


def _resolve_key(document: dict[str, Any], key_file: str | Path | None, provider: SecretProvider | None) -> bytes:
    if key_file:
        return load_key_file(key_file)
    env_key = os.environ.get(KEY_FILE_ENV)
    if env_key:
        return load_key_file(env_key)
    ref = ((document.get("security") or {}).get("config_signature") or {}).get("key_ref")
    if ref and provider is not None:
        try:
            return parse_key_material(provider.get(str(ref)).encode("utf-8"))
        except AppError as exc:
            raise AppError(
                "CFG-5002",
                f"无法取得配置签名密钥：{exc.message}",
                doc_ref="§3.4",
            ) from exc
    raise AppError(
        "CFG-5002",
        f"无法取得配置签名密钥：请给 --key-file、设 {KEY_FILE_ENV}，或提供可解析的 key_ref",
        doc_ref="§3.4",
    )


def load_config(
    config_path: str | Path,
    *,
    key_file: str | Path | None = None,
    provider: SecretProvider | None = None,
) -> LoadedConfig:
    path = Path(config_path)
    if not path.is_file():
        raise AppError("CFG-5002", f"配置文件不存在：{path}", doc_ref="§3.4")

    # 先从明文里取 key_ref（引用名不是密钥），再用它验签；验签通过后才信任整份文档。
    try:
        peek = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AppError("CFG-5002", f"配置不是合法 JSON：{exc}", doc_ref="§3.4") from exc
    if not isinstance(peek, dict):
        raise AppError("CFG-5002", "配置根节点必须是对象", doc_ref="§3.4")

    verify_file(path, _resolve_key(peek, key_file, provider))

    try:
        validate(peek)
    except ContractValidationError as exc:
        raise AppError("CFG-5002", f"配置不符合 config/1：{exc}", doc_ref="§3.4") from exc

    settings = Settings.from_document(peek, base_dir=path.parent)
    return LoadedConfig(path=path, document=peek, settings=settings)
