"""安装目录规范与 install-state 的单测（纯路径逻辑，不碰 Windows）。"""

from __future__ import annotations

import json

from app.deploy import paths


def test_current_pointer_roundtrip(tmp_path):
    assert paths.read_current(tmp_path) is None
    paths.write_current(tmp_path, "1.0.0")
    assert paths.read_current(tmp_path) == "1.0.0"
    assert paths.current_file(tmp_path).read_text(encoding="utf-8") == "1.0.0\n"


def test_installed_versions_and_previous(tmp_path):
    for version in ("0.9.0", "1.0.0", "1.1.0"):
        (tmp_path / "versions" / version).mkdir(parents=True)
    paths.write_current(tmp_path, "1.1.0")
    assert paths.installed_versions(tmp_path) == ["0.9.0", "1.0.0", "1.1.0"]
    assert paths.previous_version(tmp_path) == "1.0.0"


def test_state_merge_and_read(tmp_path):
    paths.write_state(tmp_path, {"data_dir": "D:/AIInvoiceData", "console_port": 8721})
    paths.write_state(tmp_path, {"console_port": 8722})
    document = json.loads(paths.state_file(tmp_path).read_text(encoding="utf-8"))
    assert document["data_dir"] == "D:/AIInvoiceData"
    assert document["console_port"] == 8722
    assert document["schema"] == paths.STATE_SCHEMA
    assert paths.read_state(tmp_path)["console_port"] == 8722


def test_data_dir_precedence(tmp_path):
    assert paths.data_dir(tmp_path) == tmp_path / "data"
    paths.write_state(tmp_path, {"data_dir": str(tmp_path / "custom")})
    assert paths.data_dir(tmp_path) == tmp_path / "custom"
    assert paths.data_dir(tmp_path, tmp_path / "explicit") == tmp_path / "explicit"


def test_console_port_falls_back_on_garbage(tmp_path):
    paths.write_state(tmp_path, {"console_port": "not-a-port"})
    assert paths.console_port(tmp_path) == paths.DEFAULT_PORT
    paths.write_state(tmp_path, {"console_port": 9000})
    assert paths.console_port(tmp_path) == 9000


def test_atomic_write_creates_parent_and_replaces(tmp_path):
    target = tmp_path / "nested" / "file.txt"
    paths.atomic_write_text(target, "first\n")
    paths.atomic_write_text(target, "second\n")
    assert target.read_text(encoding="utf-8") == "second\n"
    assert [item.name for item in target.parent.iterdir()] == ["file.txt"]
