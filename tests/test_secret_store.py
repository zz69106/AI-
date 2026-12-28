"""本机凭据库与 DPAPI provider 的单测。

Windows 专属的 DPAPI 分支无法在 Linux 上执行，所以这里覆盖的是：
- 非 Windows 降级路径（AES-256-GCM 本机密钥）的真实加解密；
- 库文件不出现明文、权限 0600、原子替换；
- 各种"解不开"的场景都翻成人话（CFG-5001），并把 ref 与路径带出来；
- 命名空间隔离：单位库密码与部署凭据的密文不可互换。
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from app.config.secrets import DpapiSecretProvider, EnvSecretProvider, resolve_provider
from app.errors import AppError
from app.security.local_secret import SecretCipher
from app.security.secret_store import SecretStore


def store_at(tmp_path):
    return SecretStore(tmp_path / "secrets" / "secrets.json", backend="localkey")


def test_set_get_roundtrip_and_no_plaintext_on_disk(tmp_path):
    store = store_at(tmp_path)
    store.set("wecom.secret", "S3cr3t-机器人")
    store.set("model.api_key", "sk-model-123")

    assert store.get("wecom.secret") == "S3cr3t-机器人"
    assert store.get("model.api_key") == "sk-model-123"
    assert store.refs() == ["model.api_key", "wecom.secret"]

    raw = store.path.read_text(encoding="utf-8")
    assert "S3cr3t" not in raw and "sk-model-123" not in raw
    document = json.loads(raw)
    assert document["schema"] == "secrets/1"
    assert set(document["entries"]) == {"wecom.secret", "model.api_key"}
    # 非 Windows 降级：密文带算法前缀，换后端/损坏时能报"解不开"
    assert document["entries"]["wecom.secret"].startswith("localkey:v1:")


def test_store_file_is_owner_only(tmp_path):
    store = store_at(tmp_path)
    store.set("wecom.secret", "x")
    mode = stat.S_IMODE(os.stat(store.path).st_mode)
    assert mode == 0o600


def test_missing_store_is_human_readable(tmp_path):
    store = store_at(tmp_path)
    with pytest.raises(AppError) as excinfo:
        store.get("wecom.secret")
    assert excinfo.value.code == "CFG-5001"
    assert "配置向导" in excinfo.value.message
    assert str(store.path) in excinfo.value.message


def test_missing_ref_names_the_ref(tmp_path):
    store = store_at(tmp_path)
    store.set("wecom.secret", "x")
    with pytest.raises(AppError) as excinfo:
        store.get("model.api_key")
    assert excinfo.value.code == "CFG-5001"
    assert "model.api_key" in excinfo.value.message


def test_corrupt_store_is_human_readable(tmp_path):
    store = store_at(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{not json", encoding="utf-8")
    with pytest.raises(AppError) as excinfo:
        store.get("wecom.secret")
    assert excinfo.value.code == "CFG-5001"
    assert "删掉" in excinfo.value.message


def test_empty_value_is_rejected(tmp_path):
    store = store_at(tmp_path)
    with pytest.raises(AppError) as excinfo:
        store.set("wecom.secret", "   ")
    assert excinfo.value.code == "CFG-5001"


def test_delete_is_idempotent(tmp_path):
    store = store_at(tmp_path)
    assert store.delete("nope") is False
    store.set("wecom.secret", "x")
    assert store.delete("wecom.secret") is True
    assert store.refs() == []


def test_namespace_isolated_from_console_password(tmp_path):
    store = store_at(tmp_path)
    store.set("wecom.secret", "x")
    console = SecretCipher(key_path=tmp_path / "console-secret.key", backend="localkey")
    sealed = store.path.read_text(encoding="utf-8")
    token = json.loads(sealed)["entries"]["wecom.secret"]
    with pytest.raises(AppError):
        console.decrypt(token)


def test_dpapi_provider_reads_same_store(tmp_path):
    store = store_at(tmp_path)
    store.set("lemon.api_key", "lemon-key")
    provider = DpapiSecretProvider(store)
    assert provider.get("lemon.api_key") == "lemon-key"
    described = provider.describe()
    assert described["backend"] == "localkey"
    assert described["exists"] is True


def test_dpapi_provider_without_store_points_to_wizard(tmp_path):
    provider = DpapiSecretProvider(SecretStore(tmp_path / "secrets.json", backend="localkey"))
    with pytest.raises(AppError) as excinfo:
        provider.get("wecom.secret")
    assert excinfo.value.code == "CFG-5001"
    assert "配置向导" in excinfo.value.message


def test_resolve_provider_prefers_env_only_when_asked(monkeypatch, tmp_path):
    monkeypatch.setenv("INVOICE_SECRET_STORE", str(tmp_path / "secrets.json"))
    assert isinstance(resolve_provider(allow_env=True), EnvSecretProvider)
    assert isinstance(resolve_provider(allow_env=False), DpapiSecretProvider)


def test_env_provider_message_names_variable(monkeypatch):
    monkeypatch.delenv("INVOICE_SECRET_WECOM_SECRET", raising=False)
    with pytest.raises(AppError) as excinfo:
        EnvSecretProvider({}).get("wecom.secret")
    assert "INVOICE_SECRET_WECOM_SECRET" in excinfo.value.message


def test_parse_key_material_accepts_hex_and_raw():
    from app.config.signature import parse_key_material

    key = b"\x01" * 32
    assert parse_key_material(key.hex().encode("ascii")) == key
    assert parse_key_material(key) == key
    with pytest.raises(AppError):
        parse_key_material(b"  \n")


def test_config_signature_key_resolved_from_store(tmp_path):
    """签名密钥存在凭据库里（hex 文本）时，验签要按 32 字节处理，而不是 64 个 ASCII 字符。"""
    import json as _json

    from app.config.loader import load_config
    from app.config.signature import sign_file

    document = _json.loads(
        (Path(__file__).resolve().parents[1] / "config" / "config.example.json").read_text(encoding="utf-8")
    )
    document["storage"]["local_runtime"]["path"] = str(tmp_path / "runtime.db")
    document["storage"]["local_archive"]["path"] = str(tmp_path / "archive")
    config_path = tmp_path / "config.json"
    config_path.write_text(_json.dumps(document, ensure_ascii=False), encoding="utf-8")

    key = b"\x02" * 32
    sign_file(config_path, key)
    store = store_at(tmp_path)
    store.set("security.config_signing_key", key.hex())

    loaded = load_config(config_path, provider=DpapiSecretProvider(store))
    assert loaded.settings.tenant_id == "tenant-demo"

    store.set("security.config_signing_key", (b"\x03" * 32).hex())
    with pytest.raises(AppError) as excinfo:
        load_config(config_path, provider=DpapiSecretProvider(store))
    assert excinfo.value.code == "CFG-5002"
