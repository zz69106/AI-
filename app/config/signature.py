"""配置签名（§3.4 / §2.5 验收 8）：HMAC-SHA256，验签失败一律拒绝启动并报 ``CFG-5002``。

契约未定义签名值放哪（README 含糊清单第 22 条），本实现取**旁挂签名文件**：
``config.json`` 旁边一个 ``config.json.sig``，内容 ``{"algo","value","signed_at"}``。
选择旁挂而不塞进配置本体的理由：契约字段只增不改，签名进本体就要新增字段；旁挂不动契约。

签名对象是**配置文件原始字节**（不做 JSON 规范化），避免"规范化口径不同导致签名不可复现"。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

from app.clock import iso, SystemClock
from app.errors import AppError

SIG_SUFFIX = ".sig"
ALGO = "hmac-sha256"


def parse_key_material(raw: bytes) -> bytes:
    """密钥字节：允许 hex（64 字符）或原始字节两种写法。

    凭据库里存的是文本（hex），文件里可能是原始 32 字节，两种都要认，
    否则"签名验证失败"会被误判成配置被改过。
    """
    data = raw.strip()
    if not data:
        raise AppError("CFG-5002", "签名密钥为空", doc_ref="§3.4")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return data
    if len(text) == 64:
        try:
            return bytes.fromhex(text)
        except ValueError:
            pass
    return data


def load_key_file(path: str | Path) -> bytes:
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise AppError("CFG-5002", f"签名密钥文件读不出来：{path}（{exc}）", doc_ref="§3.4") from exc
    if not raw.strip():
        raise AppError("CFG-5002", f"签名密钥文件为空：{path}", doc_ref="§3.4")
    return parse_key_material(raw)


def compute(data: bytes, key: bytes) -> str:
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def sign_file(config_path: str | Path, key: bytes, *, clock=None) -> Path:
    path = Path(config_path)
    data = path.read_bytes()
    payload = {
        "algo": ALGO,
        "value": compute(data, key),
        "signed_at": iso((clock or SystemClock()).now()),
    }
    sig_path = path.with_name(path.name + SIG_SUFFIX)
    sig_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return sig_path


def verify_file(config_path: str | Path, key: bytes) -> None:
    path = Path(config_path)
    sig_path = path.with_name(path.name + SIG_SUFFIX)
    if not sig_path.exists():
        raise AppError("CFG-5002", f"配置缺少签名文件：{sig_path.name}，拒绝启动", doc_ref="§3.4")
    try:
        payload = json.loads(sig_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AppError("CFG-5002", f"签名文件不可读：{exc}", doc_ref="§3.4") from exc
    if payload.get("algo") != ALGO:
        raise AppError("CFG-5002", f"签名算法不支持：{payload.get('algo')!r}", doc_ref="§3.4")
    expected = compute(path.read_bytes(), key)
    if not hmac.compare_digest(str(payload.get("value", "")), expected):
        raise AppError("CFG-5002", "配置签名校验失败（内容被改动或密钥不符），拒绝启动", doc_ref="§3.4")
