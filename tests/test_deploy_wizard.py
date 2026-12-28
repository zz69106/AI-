"""配置向导的单测：校验口径、配置生成、凭据落库、签名回读、重配置不换备份密钥。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config.loader import load_config
from app.deploy import paths, wizard
from app.security.secret_store import SecretStore

REPO_ROOT = Path(__file__).resolve().parents[1]


def answers(**overrides) -> wizard.Answers:
    base = dict(
        agency_name="杭州测试代理记账",
        corpid="ww1234567890abcd",
        bot_id="bot-0001",
        bot_secret="secret-abcdefg",
        model_api_key="sk-model-123456",
        model_name="deepseek-chat",
        confirmer_ids=["user001", "user002"],
        lemon_mode="stub",
        console_port=8790,
    )
    base.update(overrides)
    return wizard.Answers(**base)


# ---------------------------------------------------------------------------
# 校验：错的时候要说人话
# ---------------------------------------------------------------------------


def test_corpid_rejects_agent_id_and_explains():
    with pytest.raises(wizard.WizardError) as excinfo:
        wizard.validate_corpid("1000002")
    assert "ww 开头" in excinfo.value.fix
    assert "AgentId" in excinfo.value.fix


def test_corpid_accepts_real_shape():
    assert wizard.validate_corpid(" ww1234567890abcd ") == "ww1234567890abcd"


def test_bot_id_rejects_spaces():
    with pytest.raises(wizard.WizardError) as excinfo:
        wizard.validate_bot_id("bot 001")
    assert "空格" in excinfo.value.message


def test_secret_rejects_short_value():
    with pytest.raises(wizard.WizardError) as excinfo:
        wizard.validate_secret("abc", what="机器人 Secret")
    assert "机器人 Secret" in excinfo.value.message


def test_confirmers_reject_demo_ids():
    with pytest.raises(wizard.WizardError) as excinfo:
        wizard.validate_user_ids("zhangsan,lisi")
    assert "示例值" in excinfo.value.message


def test_confirmers_split_chinese_comma():
    assert wizard.validate_user_ids("a，b;c") == ["a", "b", "c"]


def test_port_range():
    with pytest.raises(wizard.WizardError):
        wizard.validate_port(80)
    with pytest.raises(wizard.WizardError):
        wizard.validate_port("abc")
    assert wizard.validate_port("8720") == 8720


def test_lemon_real_requires_existing_launcher(tmp_path):
    with pytest.raises(wizard.WizardError) as excinfo:
        wizard.validate_lemon("real", str(tmp_path / "missing.exe"), "", "key-12345678")
    assert "skill-launcher.exe" in excinfo.value.message


def test_lemon_stub_clears_paths():
    assert wizard.validate_lemon("stub", "/whatever", "/runtime", "") == ("stub", "", "")


# ---------------------------------------------------------------------------
# 生成与落盘
# ---------------------------------------------------------------------------


def test_apply_writes_signed_config_and_secrets(tmp_path):
    root = tmp_path / "root"
    data = tmp_path / "data"
    summary = wizard.apply(answers(), root=root, data=data)

    config_path = data / "config" / "config.json"
    key_path = data / "config" / "config.key"
    assert config_path.is_file() and key_path.is_file()
    assert (data / "config" / "config.json.sig").is_file()

    loaded = load_config(config_path, key_file=key_path)
    assert loaded.settings.corpid == "ww1234567890abcd"
    assert loaded.settings.agent_id == "bot-0001"
    assert loaded.settings.runtime_db_path == (data / "runtime.db").resolve()
    assert loaded.settings.archive_path == (data / "archive").resolve()
    assert loaded.settings.authorized_confirmer_ids == ("user001", "user002")
    assert loaded.settings.lemon_mode == "stub"

    # 只替换模板值，不新增字段
    template = json.loads((REPO_ROOT / "config" / "config.example.json").read_text(encoding="utf-8"))
    assert set(loaded.document) == set(template)
    assert set(loaded.document["wecom"]) == set(template["wecom"])

    store = SecretStore(data / "secrets" / "secrets.json")
    assert store.get("wecom.secret") == "secret-abcdefg"
    assert store.get("model.api_key") == "sk-model-123456"
    assert len(store.get("security.config_signing_key")) == 64
    assert len(store.get("backup.key")) == 64
    assert "lemon.api_key" not in store.refs()  # stub 模式不需要柠檬云 Key

    assert summary["corpid"] == "ww1234567890abcd"
    assert "secret-abcdefg" not in json.dumps(summary, ensure_ascii=False)

    state = json.loads((root / "install-state.json").read_text(encoding="utf-8"))
    assert state["console_port"] == 8790


def test_reconfigure_keeps_backup_key_and_backs_up_config(tmp_path):
    root = tmp_path / "root"
    data = tmp_path / "data"
    wizard.apply(answers(), root=root, data=data)
    store = SecretStore(data / "secrets" / "secrets.json")
    first_backup_key = store.get("backup.key")
    first_signing_key = (data / "config" / "config.key").read_text(encoding="ascii").strip()

    wizard.apply(answers(agency_name="换了个名字", console_port=8791), root=root, data=data)

    backups = list((data / "config").glob("config.json.bak-*"))
    assert len(backups) == 1
    assert SecretStore(data / "secrets" / "secrets.json").get("backup.key") == first_backup_key
    # 签名密钥默认沿用：换密钥会让旧签名全部失效
    assert (data / "config" / "config.key").read_text(encoding="ascii").strip() == first_signing_key
    assert load_config(data / "config" / "config.json", key_file=data / "config" / "config.key")


def test_invalid_answers_do_not_touch_config(tmp_path):
    root = tmp_path / "root"
    data = tmp_path / "data"
    with pytest.raises(wizard.WizardError):
        wizard.apply(answers(confirmer_ids=["zhangsan"]), root=root, data=data)
    assert not (data / "config" / "config.json").exists()


def test_noninteractive_main_with_answers_file(tmp_path, monkeypatch):
    root = tmp_path / "root"
    data = tmp_path / "data"
    answers_file = tmp_path / "answers.json"
    answers_file.write_text(
        json.dumps(
            {
                "机构名称": "杭州测试代理记账",
                "企业 ID": "ww1234567890abcd",
                "机器人 Bot ID": "bot-0001",
                "机器人 Secret": "secret-abcdefg",
                "模型 Key": "sk-model-123456",
                "开票确认人": "user001,user002",
                "看板端口": "8790",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code = wizard.main(
        [
            "--root",
            str(root),
            "--data-dir",
            str(data),
            "--answers",
            str(answers_file),
            "--force",
        ]
    )
    assert code == 0
    assert (data / "config" / "config.json").is_file()
    assert paths.config_dir(data).joinpath("config.key").is_file()
