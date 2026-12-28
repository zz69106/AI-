"""启动器的单测：端口退让、退避表、日志轮转、单实例、命令行拼装、缺配置的提示。"""

from __future__ import annotations

import socket

from app.deploy import launcher, paths


def test_pick_port_skips_occupied():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        occupied = holder.getsockname()[1]
        chosen = launcher.pick_port(occupied)
    assert chosen != occupied
    assert chosen > occupied


def test_backoff_schedule():
    assert launcher.backoff_delay(0) == 0
    assert launcher.backoff_delay(1) == 3
    assert launcher.backoff_delay(2) == 10
    assert launcher.backoff_delay(3) == 30
    assert launcher.backoff_delay(4) is None


def test_rotating_sink_keeps_bounded_files(tmp_path):
    path = tmp_path / "wecom-20261228.log"
    sink = launcher.RotatingSink(path, max_bytes=40, keep=2)
    for index in range(10):
        sink.write(f"line-{index:02d}-0123456789\n".encode())
    sink.close()
    assert path.is_file()
    assert (tmp_path / "wecom-20261228.log.1").is_file()
    assert not (tmp_path / "wecom-20261228.log.3").exists()
    assert path.stat().st_size <= 40


def test_build_services_wires_config_key_port_and_token(tmp_path):
    data = tmp_path / "data"
    services = launcher.build_services(
        python=tmp_path / "python.exe", data=data, port=8790, open_browser=False
    )
    by_name = {item.name: item for item in services}
    assert set(by_name) == {"wecom", "console"}
    wecom = " ".join(by_name["wecom"].args)
    console = " ".join(by_name["console"].args)
    assert "serve-wecom" in wecom
    assert "--lock-file" in wecom
    assert str(data / "config" / "config.json") in wecom
    assert str(data / "config" / "config.key") in wecom
    assert "serve-console" in console
    assert "--port 8790" in console
    assert str(data / "console-token.txt") in console
    assert "--no-open-browser" in console
    assert "--allow-env-secrets" not in wecom  # 生产走原生 DpapiSecretProvider


def test_single_instance_lock(tmp_path):
    path = tmp_path / "launcher.lock"
    first = launcher.LauncherLock(path)
    second = launcher.LauncherLock(path)
    assert first.acquire() is True
    assert second.acquire() is False
    first.release()
    assert second.acquire() is True
    second.release()


def test_run_without_config_prints_next_step(tmp_path, capsys):
    root = tmp_path / "root"
    data = tmp_path / "data"
    root.mkdir()
    (root / "current.txt").write_text("1.0.0\n", encoding="utf-8")
    code = launcher.run(root=root, data_override=data, open_browser=False)
    assert code == launcher.EXIT_CONFIG
    output = capsys.readouterr().out
    assert "setup-config.cmd" in output
    assert "还没有配置" in output
    # 失败后锁要释放，否则用户修好配置再双击会被当成"已在运行"
    lock = launcher.LauncherLock(root / "launcher.lock")
    assert lock.acquire() is True
    lock.release()


def test_second_instance_points_to_running_console(tmp_path, capsys):
    root = tmp_path / "root"
    data = tmp_path / "data"
    root.mkdir()
    paths.write_state(root, {"console_port": 8795})
    holder = launcher.LauncherLock(root / "launcher.lock")
    assert holder.acquire() is True
    try:
        code = launcher.run(root=root, data_override=data, open_browser=False)
    finally:
        holder.release()
    assert code == launcher.EXIT_OK
    assert "http://127.0.0.1:8795/" in capsys.readouterr().out


def test_today_log_path_has_date(tmp_path):
    path = launcher.today_log_path(tmp_path, "console")
    assert path.parent == tmp_path
    assert path.name.startswith("console-")
    assert path.suffix == ".log"


def test_redact_console_token_before_log():
    assert launcher.redact_for_log("一次性口令：abc123XYZ") == "一次性口令：***"
    assert launcher.redact_for_log("普通日志保持原样") == "普通日志保持原样"


def test_run_without_python_says_reinstall(tmp_path, capsys):
    root = tmp_path / "root"
    data = tmp_path / "data"
    (root / "versions" / "1.0.0").mkdir(parents=True)
    (root / "current.txt").write_text("1.0.0\n", encoding="utf-8")
    (data / "config").mkdir(parents=True)
    (data / "config" / "config.json").write_text("{}", encoding="utf-8")
    code = launcher.run(root=root, data_override=data, open_browser=False)
    assert code == launcher.EXIT_ENV
    assert "Python" in capsys.readouterr().out


def test_run_reports_migrate_failure(tmp_path, capsys):
    root = tmp_path / "root"
    data = tmp_path / "data"
    python_dir = root / "versions" / "1.0.0" / "python"
    python_dir.mkdir(parents=True)
    (root / "versions" / "1.0.0" / "src").mkdir(parents=True)
    fake = python_dir / "python"
    fake.write_text("#!/bin/sh\necho 'boom: config 坏了'\nexit 2\n", encoding="utf-8")
    fake.chmod(0o755)
    (root / "current.txt").write_text("1.0.0\n", encoding="utf-8")
    (data / "config").mkdir(parents=True)
    (data / "config" / "config.json").write_text("{}", encoding="utf-8")
    (data / "config" / "config.key").write_text("00" * 32 + "\n", encoding="ascii")
    code = launcher.run(root=root, data_override=data, open_browser=False)
    output = capsys.readouterr().out
    assert code == launcher.EXIT_ENV
    assert "boom" in output
    assert "doctor.cmd" in output
