"""安装器 / 安装包组装 / 自检的单测（在 Linux 上跑，不需要 Windows）。

覆盖的是"离线也能证明"的部分：
- 清单校验：坏包、缺文件当场拒绝，报的是人话；
- 幂等安装：重复装同一版本不重复解包、不覆盖 data；
- wheel 解包映射（含 .data/purelib）；
- 组包产物：manifest、入口脚本、CRLF、README；
- 自检的判定与退出码、配置/凭据/库/端口的检查口径。
"""

from __future__ import annotations

import importlib.util
import json
import socket
import sqlite3
import sys
import types
import zipfile
from pathlib import Path

import pytest

from app.config.signature import sign_file
from app.deploy import doctor

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


setup_mod = _load("deploy_setup", REPO_ROOT / "scripts" / "deploy" / "windows" / "setup.py")
build_mod = _load("deploy_build", REPO_ROOT / "scripts" / "deploy" / "build_bundle.py")


# ---------------------------------------------------------------------------
# 夹具：一个最小可安装的 payload
# ---------------------------------------------------------------------------


def make_wheel(path: Path, package: str = "demo_pkg", version: str = "1.0") -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(f"{package}/__init__.py", "VALUE = 42\n")
        archive.writestr(
            f"{package}-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n",
        )
        archive.writestr(f"{package}-{version}.dist-info/RECORD", "")
    return path


def make_payload(tmp_path: Path, *, version: str = "1.0.0", tamper: bool = False) -> Path:
    payload = tmp_path / "payload"
    python_dir = payload / "python"
    python_dir.mkdir(parents=True)
    (python_dir / "python.exe").write_bytes(b"fake-python")
    (python_dir / "python313.zip").write_bytes(b"fake-stdlib")
    (python_dir / "python313._pth").write_text("#import site\n", encoding="utf-8")
    wheels = payload / "wheels"
    wheels.mkdir()
    make_wheel(wheels / "demo_pkg-1.0-py3-none-any.whl")
    app_dir = payload / "src" / "app"
    app_dir.mkdir(parents=True)
    (app_dir / "__init__.py").write_text("", encoding="utf-8")
    (payload / "src" / "app" / "cli.py").write_text("# cli\n", encoding="utf-8")
    build_mod.build_manifest(
        payload, version=version, python_version="3.13.7", stdlib_zip="python313.zip"
    )
    if tamper:
        (app_dir / "cli.py").write_text("# tampered\n", encoding="utf-8")
    return payload


def make_python_zip(tmp_path: Path) -> Path:
    target = tmp_path / "python-3.13.7-embed-amd64.zip"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("python.exe", b"fake-python")
        archive.writestr("python313.zip", b"fake-stdlib")
        archive.writestr("python313._pth", "#import site\n")
    return target


# ---------------------------------------------------------------------------
# 清单校验
# ---------------------------------------------------------------------------


def test_verify_payload_ok(tmp_path):
    payload = make_payload(tmp_path)
    manifest = setup_mod.verify_payload(payload)
    assert manifest["version"] == "1.0.0"
    assert "python/python.exe" in manifest["files"]


def test_verify_payload_rejects_tampered_file(tmp_path):
    payload = make_payload(tmp_path, tamper=True)
    with pytest.raises(setup_mod.StepError) as excinfo:
        setup_mod.verify_payload(payload)
    error = excinfo.value
    assert error.step == 2
    assert "内容不一致" in error.message
    assert "重新解压" in error.fix


def test_verify_payload_rejects_missing_file(tmp_path):
    payload = make_payload(tmp_path)
    (payload / "src" / "app" / "cli.py").unlink()
    with pytest.raises(setup_mod.StepError) as excinfo:
        setup_mod.verify_payload(payload)
    assert "缺文件" in excinfo.value.message


def test_pth_content_points_to_site_packages_and_src():
    content = setup_mod.pth_content("python313.zip")
    assert "..\\site-packages" in content
    assert "..\\src" in content
    assert content.strip().endswith("import site")


# ---------------------------------------------------------------------------
# 安装 / 幂等 / 不覆盖数据
# ---------------------------------------------------------------------------


def test_install_then_reinstall_is_idempotent_and_keeps_data(tmp_path):
    payload = make_payload(tmp_path)
    root = tmp_path / "install"
    data = tmp_path / "data"

    assert setup_mod.install(payload=payload, root=root, data=data, force=True, skip_doctor=True) == 0
    assert (root / "current.txt").read_text(encoding="utf-8").strip() == "1.0.0"
    version_dir = root / "versions" / "1.0.0"
    assert (version_dir / "site-packages" / "demo_pkg" / "__init__.py").is_file()
    assert (version_dir / "site-packages" / ".installed.json").is_file()
    for name in ("doctor.cmd", "launch.cmd", "setup-config.cmd", "_make_shortcut.ps1"):
        assert (root / "bin" / name).is_file(), name
    assert b"\r\n" in (root / "bin" / "launch.cmd").read_bytes()
    assert (root / "install-state.json").is_file()
    assert (data / "config").is_dir() and (data / "secrets").is_dir()

    marker = (version_dir / "site-packages" / ".installed.json").read_text(encoding="utf-8")
    (data / "config" / "config.json").write_text('{"keep": 1}', encoding="utf-8")

    assert setup_mod.install(payload=payload, root=root, data=data, force=True, skip_doctor=True) == 0
    assert (version_dir / "site-packages" / ".installed.json").read_text(encoding="utf-8") == marker
    assert (data / "config" / "config.json").read_text(encoding="utf-8") == '{"keep": 1}'


def test_install_rejects_broken_payload_before_touching_disk(tmp_path):
    payload = make_payload(tmp_path, tamper=True)
    root = tmp_path / "install"
    assert setup_mod.install(payload=payload, root=root, data=tmp_path / "data", force=True) == 3
    assert not (root / "current.txt").exists()


def test_detect_mode_fresh_repair_upgrade(tmp_path):
    (tmp_path / "versions" / "1.0.0").mkdir(parents=True)
    assert setup_mod.detect_mode(tmp_path, "1.0.0") == "fresh"
    setup_mod.write_current(tmp_path, "1.0.0")
    assert setup_mod.detect_mode(tmp_path, "1.0.0") == "repair"
    assert setup_mod.detect_mode(tmp_path, "1.1.0") == "upgrade"


def test_wheel_entries_maps_data_purelib_only():
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("demo/__init__.py", "")
        archive.writestr("demo-1.0.data/purelib/extra.py", "")
        archive.writestr("demo-1.0.data/scripts/run.exe", "")
        archive.writestr("demo-1.0.dist-info/RECORD", "")
    buffer.seek(0)
    with zipfile.ZipFile(buffer) as archive:
        mapping = dict(setup_mod.wheel_entries(archive))
    assert "demo/__init__.py" in mapping
    assert "extra.py" in mapping
    assert not any("scripts" in item for item in mapping)


# ---------------------------------------------------------------------------
# 组包
# ---------------------------------------------------------------------------


def test_assemble_builds_manifest_and_zip(tmp_path):
    python_zip = make_python_zip(tmp_path)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    make_wheel(wheels / "demo_pkg-1.0-py3-none-any.whl")

    result = build_mod.assemble(
        version="2.0.0",
        out_dir=tmp_path / "dist",
        cache_dir=tmp_path / "cache",
        python_version="3.13.7",
        python_zip=python_zip,
        wheels_dir=wheels,
        make_zip=True,
    )
    target = Path(result["target"])
    assert target.is_file() and target.name == "AIInvoice-Setup-2.0.0.zip"

    staging = Path(result["staging"])
    manifest = json.loads((staging / "payload" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == build_mod.MANIFEST_SCHEMA
    assert manifest["version"] == "2.0.0"
    assert manifest["python"]["stdlib_zip"] == "python313.zip"
    assert any(name.endswith("demo_pkg-1.0-py3-none-any.whl") for name in manifest["wheels"])
    assert "src/app/cli.py" in manifest["files"]

    with zipfile.ZipFile(target) as archive:
        names = archive.namelist()
        assert "setup.cmd" in names and "setup.py" in names
        assert "payload/manifest.json" in names
        assert "payload/src/app/cli.py" in names
        assert "payload/python/python.exe" in names
        assert b"\r\n" in archive.read("setup.cmd")
        assert "AI 自动开票系统" in archive.read("README-先读我.txt").decode("utf-8")


def test_zip_setup_is_deterministic(tmp_path):
    source = tmp_path / "src"
    (source / "a").mkdir(parents=True)
    (source / "a" / "x.txt").write_text("hello", encoding="utf-8")
    first = build_mod.zip_setup(source, tmp_path / "one.zip")
    second = build_mod.zip_setup(source, tmp_path / "two.zip")
    assert first.read_bytes() == second.read_bytes()


def test_assemble_rejects_bad_version(tmp_path):
    with pytest.raises(build_mod.BuildError):
        build_mod.assemble(
            version="1.0 beta",
            out_dir=tmp_path,
            cache_dir=tmp_path,
            python_version="3.13.7",
            python_zip=make_python_zip(tmp_path),
            wheels_dir=tmp_path,
            make_zip=False,
        )


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


def _signed_config(tmp_path: Path) -> tuple[Path, Path]:
    document = json.loads((REPO_ROOT / "config" / "config.example.json").read_text(encoding="utf-8"))
    document["storage"]["local_runtime"]["path"] = str(tmp_path / "runtime.db")
    document["storage"]["local_archive"]["path"] = str(tmp_path / "archive")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    key_path = tmp_path / "config.key"
    key = b"k" * 32
    key_path.write_bytes(key.hex().encode("ascii") + b"\n")
    sign_file(config_path, key)
    return config_path, key_path


def test_check_config_passes_for_signed_config(tmp_path):
    config_path, key_path = _signed_config(tmp_path)
    check, loaded = doctor.check_config(
        config_path, key_path, tmp_path / "secrets" / "secrets.json", require=True
    )
    assert check.status == doctor.PASS
    assert loaded is not None
    assert loaded.settings.corpid == "ww-demo-corp"


def test_check_config_missing_is_warning_until_required(tmp_path):
    missing = tmp_path / "config.json"
    soft, loaded = doctor.check_config(missing, None, tmp_path / "secrets.json")
    assert soft.status == doctor.WARN
    assert loaded is None
    hard, _ = doctor.check_config(missing, None, tmp_path / "secrets.json", require=True)
    assert hard.status == doctor.FAIL
    assert hard.exit_code == doctor.EXIT_CONFIG
    assert "配置向导" in hard.fix


def test_check_secrets_lists_missing_refs(tmp_path):
    config_path, key_path = _signed_config(tmp_path)
    _, loaded = doctor.check_config(config_path, key_path, tmp_path / "secrets.json", require=True)
    check = doctor.check_secrets(loaded, tmp_path / "secrets" / "secrets.json")
    assert check.status == doctor.FAIL
    assert "没填" in check.detail
    assert "wecom.secret" in check.detail
    assert check.exit_code == doctor.EXIT_CONFIG


def test_check_database_reports_ok_and_missing(tmp_path):
    db_path = tmp_path / "runtime.db"
    loaded = types.SimpleNamespace(settings=types.SimpleNamespace(runtime_db_path=db_path))
    assert doctor.check_database(loaded).status == doctor.WARN
    connection = sqlite3.connect(db_path)
    connection.execute("CREATE TABLE demo (id INTEGER)")
    connection.commit()
    connection.close()
    check = doctor.check_database(loaded)
    assert check.status == doctor.PASS
    assert "1 张表" in check.detail


def test_check_port_detects_occupied_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        port = holder.getsockname()[1]
        occupied = doctor.check_port(port)
    assert occupied.status == doctor.WARN
    assert str(port) in occupied.detail


def test_exit_code_priority():
    def item(status, code):
        return doctor.Check("k", "t", status, "d", "", code)

    assert doctor.exit_code_of([item(doctor.PASS, 0), item(doctor.WARN, 3)]) == 0
    assert doctor.exit_code_of([item(doctor.FAIL, 4), item(doctor.FAIL, 2)]) == 2
    assert doctor.exit_code_of([item(doctor.FAIL, 4)]) == 4
    assert doctor.exit_code_of([item(doctor.PASS, 0)]) == 0


def test_render_is_readable_without_unicode_symbols(tmp_path):
    checks = [doctor.check_python(), doctor.check_disk(tmp_path)]
    text = doctor.render(checks, root=tmp_path, data=tmp_path / "data")
    assert "[OK]" in text
    assert "✓" not in text and "✗" not in text
    assert "结论：" in text


def test_bin_scripts_point_at_current_version(tmp_path):
    layout = setup_mod.ensure_layout(tmp_path / "root", "1.0.0", tmp_path / "data")
    written = setup_mod.write_bin_scripts(layout)
    assert {item.name for item in written} == {"doctor.cmd", "launch.cmd", "setup-config.cmd"}
    launch = (layout["bin_dir"] / "launch.cmd").read_text(encoding="utf-8")
    assert "app.deploy.launcher" in launch
    assert "current.txt" in launch
    assert "INVOICE_SECRET_STORE" in launch
    config_cmd = (layout["bin_dir"] / "setup-config.cmd").read_text(encoding="utf-8")
    assert "app.deploy.wizard" in config_cmd


def test_create_shortcuts_is_noop_off_windows(tmp_path, capsys):
    layout = setup_mod.ensure_layout(tmp_path / "root", "1.0.0", tmp_path / "data")
    reporter = setup_mod.Reporter(None)
    setup_mod.create_shortcuts(layout, reporter)
    output = capsys.readouterr().out
    assert "跳过快捷方式" in output


def test_installer_reports_eight_steps():
    assert setup_mod.TOTAL_STEPS == 8


# ---------------------------------------------------------------------------
# 组包闸门：桌面窗口依赖必须真的在离线包里
# ---------------------------------------------------------------------------


def make_named_wheel(path: Path, dist: str, version: str, members: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, body in members.items():
            archive.writestr(name, body)
        archive.writestr(
            f"{dist}-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n",
        )
    return path


def fill_desktop_wheels(wheels: Path) -> None:
    make_named_wheel(
        wheels / "pywebview-5.4-py3-none-any.whl",
        "pywebview",
        "5.4",
        {
            "webview/__init__.py": "",
            "webview/lib/Microsoft.Web.WebView2.Core.dll": "dll",
            "webview/lib/runtimes/win-x64/native/WebView2Loader.dll": "dll",
        },
    )
    make_named_wheel(
        wheels / "pythonnet-3.0.5-py3-none-any.whl",
        "pythonnet",
        "3.0.5",
        {"pythonnet/__init__.py": "", "pythonnet/runtime/Python.Runtime.dll": "dll"},
    )
    make_named_wheel(wheels / "clr_loader-0.2.10-py3-none-any.whl", "clr_loader", "0.2.10", {"clr_loader/__init__.py": ""})
    make_named_wheel(wheels / "bottle-0.13.4-py2.py3-none-any.whl", "bottle", "0.13.4", {"bottle.py": ""})
    make_named_wheel(wheels / "proxy_tools-0.1.0-py3-none-any.whl", "proxy_tools", "0.1.0", {"proxy_tools/__init__.py": ""})


def test_verify_wheels_accepts_complete_set(tmp_path):
    fill_desktop_wheels(tmp_path)
    build_mod.verify_wheels(tmp_path)          # 不抛异常即通过


def test_verify_wheels_rejects_missing_pythonnet(tmp_path):
    fill_desktop_wheels(tmp_path)
    (tmp_path / "pythonnet-3.0.5-py3-none-any.whl").unlink()
    with pytest.raises(build_mod.BuildError) as excinfo:
        build_mod.verify_wheels(tmp_path)
    assert "pythonnet" in str(excinfo.value)


def test_verify_wheels_rejects_wheel_without_webview2_loader(tmp_path):
    fill_desktop_wheels(tmp_path)
    make_named_wheel(
        tmp_path / "pywebview-5.4-py3-none-any.whl",
        "pywebview",
        "5.4",
        {"webview/__init__.py": ""},
    )
    with pytest.raises(build_mod.BuildError) as excinfo:
        build_mod.verify_wheels(tmp_path)
    assert "WebView2Loader" in str(excinfo.value)


def test_windows_only_packages_cover_pywebview_backend():
    # pythonnet 的 marker 是 sys_platform == "win32"，Linux 构建机解析不到，必须显式补
    assert "pythonnet" in build_mod.WINDOWS_ONLY_PACKAGES
    assert "proxy-tools" in build_mod.SDIST_ONLY_PACKAGES
