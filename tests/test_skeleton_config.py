"""配置装载：验签、契约校验、Settings 投影。"""

from __future__ import annotations

import json

import pytest

from app.config.loader import load_config
from app.errors import AppError
from tests.skeleton_support import clock, write_config


def test_signed_config_loads_and_projects_settings(tmp_path):
    config_path, key_path = write_config(tmp_path)
    loaded = load_config(config_path, key_file=key_path)
    assert loaded.settings.tenant_id == "tenant-test"
    assert loaded.settings.corpid == "ww-test-corp"
    assert loaded.settings.runtime_db_path == tmp_path / "runtime.db"
    assert loaded.settings.confirm_mode == "always"


def test_tampered_config_is_refused(tmp_path):
    config_path, key_path = write_config(tmp_path)
    document = json.loads(config_path.read_text(encoding="utf-8"))
    document["invoice"]["max_amount_per_invoice"] = 999999999
    config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(AppError) as excinfo:
        load_config(config_path, key_file=key_path)
    assert excinfo.value.code == "CFG-5002"


def test_missing_signature_file_is_refused(tmp_path):
    config_path, key_path = write_config(tmp_path)
    config_path.with_name(config_path.name + ".sig").unlink()

    with pytest.raises(AppError) as excinfo:
        load_config(config_path, key_file=key_path)
    assert excinfo.value.code == "CFG-5002"


def test_config_violating_contract_is_refused(tmp_path):
    config_path, key_path = write_config(tmp_path)
    document = json.loads(config_path.read_text(encoding="utf-8"))
    document["invoice"]["require_quote"] = False  # 契约写死必须 true
    config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # 重新签名，确保失败原因是契约而不是签名
    from app.config.signature import load_key_file, sign_file

    sign_file(config_path, load_key_file(key_path))

    with pytest.raises(AppError) as excinfo:
        load_config(config_path, key_file=key_path)
    assert excinfo.value.code == "CFG-5002"
    assert "config/1" in excinfo.value.message


def test_settings_clock_is_timezone_aware():
    assert clock().now().tzinfo is not None
