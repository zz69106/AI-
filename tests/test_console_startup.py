"""看板 Windows 启动体验：口令落盘、旧进程判定、自动开浏览器、中文提示。

这些用例只碰启动辅助与 CLI 输出，不需要真的起 HTTP 服务；
合成口令一律是测试串，不涉及任何真实凭据。
"""

from __future__ import annotations

import os
import stat
from types import SimpleNamespace

import app.cli as cli
from app.console import startup
from app.console.spa import PAGE_HTML
from app.console.startup import (
    open_dashboard,
    pid_path_for,
    process_alive,
    read_pid_file,
    read_token_file,
    token_is_stale,
    write_token_file,
)


class _FakeServer:
    base_url = "http://127.0.0.1:8720"
    token = SimpleNamespace(value="TEST-TOKEN-1234567890")

    def __init__(self, settings=None) -> None:
        self.settings = settings

    def bind(self, host: str, port: int) -> None:
        self.bound = (host, port)

    def serve_forever(self) -> None:
        pass


def _console_args(token_file, *, open_browser: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        config="var/dev.config.json",
        key_file=None,
        host="127.0.0.1",
        port=8720,
        token_file=str(token_file),
        open_browser=open_browser,
    )


def _patch_console(monkeypatch) -> None:
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: SimpleNamespace(settings=object()))
    monkeypatch.setattr(cli, "ConsoleServer", _FakeServer)


def test_write_token_file_is_private_and_overwrites(tmp_path):
    target = tmp_path / "var" / "console-token.txt"

    write_token_file(target, "first-token", pid=111)
    assert read_token_file(target) == "first-token"
    assert read_pid_file(pid_path_for(target)) == 111
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE(pid_path_for(target).stat().st_mode) == 0o600

    write_token_file(target, "second-token", pid=222)
    assert read_token_file(target) == "second-token"
    assert read_pid_file(pid_path_for(target)) == 222
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # 覆盖写不留下临时文件
    assert sorted(item.name for item in target.parent.iterdir()) == [
        "console-token.pid",
        "console-token.txt",
    ]


def test_token_is_stale_only_when_recorded_process_is_gone(tmp_path, monkeypatch):
    target = tmp_path / "console-token.txt"
    assert token_is_stale(target) is False                # 没有旧文件：无需提示

    write_token_file(target, "old-token", pid=4321)
    monkeypatch.setattr(startup, "process_alive", lambda pid: pid == 4321)
    assert token_is_stale(target) is False                # 旧进程还活着

    monkeypatch.setattr(startup, "process_alive", lambda pid: False)
    assert token_is_stale(target) is True                 # 旧进程已不在


def test_process_alive_for_current_process():
    assert process_alive(os.getpid()) is True
    assert process_alive(None) is False
    assert process_alive(0) is False


def test_serve_console_open_browser_switch():
    parser = cli.build_parser()
    base = ["serve-console", "--config", "var/dev.config.json"]

    assert parser.parse_args(base).open_browser is True
    assert parser.parse_args(base + ["--open-browser"]).open_browser is True
    assert parser.parse_args(base + ["--no-open-browser"]).open_browser is False
    assert parser.parse_args(base).token_file == startup.DEFAULT_TOKEN_FILE


def test_open_dashboard_failure_is_swallowed(monkeypatch):
    def boom(_url):
        raise RuntimeError("这里没有浏览器")

    monkeypatch.setattr(startup.webbrowser, "open", boom)
    assert open_dashboard("http://127.0.0.1:8720/") is False

    monkeypatch.setattr(startup.webbrowser, "open", lambda url: True)
    assert open_dashboard("http://127.0.0.1:8720/") is True


def test_cmd_serve_console_writes_token_and_opens_browser(tmp_path, monkeypatch, capsys):
    _patch_console(monkeypatch)
    opened: list[str] = []
    monkeypatch.setattr(cli, "open_dashboard", lambda url: opened.append(url) or True)
    target = tmp_path / "var" / "console-token.txt"

    assert cli.cmd_serve_console(_console_args(target)) == 0

    out = capsys.readouterr().out
    assert "看板地址：http://127.0.0.1:8720/" in out
    assert "一次性口令：TEST-TOKEN-1234567890" in out
    assert "口令已同时写入" in out and str(target) in out
    assert "不要在此窗口按 Ctrl+C 复制文字" in out
    assert "用鼠标选中后点右键复制" in out
    assert "已更新口令" not in out
    assert opened == ["http://127.0.0.1:8720/"]
    assert read_token_file(target) == "TEST-TOKEN-1234567890"


def test_cmd_serve_console_can_skip_browser(tmp_path, monkeypatch, capsys):
    _patch_console(monkeypatch)
    opened: list[str] = []
    monkeypatch.setattr(cli, "open_dashboard", lambda url: opened.append(url) or True)

    assert cli.cmd_serve_console(_console_args(tmp_path / "token.txt", open_browser=False)) == 0
    capsys.readouterr()
    assert opened == []


def test_cmd_serve_console_reports_updated_token_for_dead_process(tmp_path, monkeypatch, capsys):
    _patch_console(monkeypatch)
    target = tmp_path / "var" / "console-token.txt"
    write_token_file(target, "OLD-TOKEN", pid=999999)
    monkeypatch.setattr(startup, "process_alive", lambda pid: False)
    monkeypatch.setattr(cli, "open_dashboard", lambda url: True)

    assert cli.cmd_serve_console(_console_args(target)) == 0

    out = capsys.readouterr().out
    assert "已更新口令" in out
    assert read_token_file(target) == "TEST-TOKEN-1234567890"


def test_login_page_mentions_token_file_and_copy_method():
    assert "var\\console-token.txt" in PAGE_HTML
    assert "不要在此窗口按 Ctrl+C" in PAGE_HTML
    assert "用鼠标选中后点右键复制" in PAGE_HTML


def test_frontend_failed_to_fetch_has_readable_fallback():
    assert "Failed to fetch" in PAGE_HTML
    assert "看板服务可能已停止，请重新运行 start-invoice.cmd" in PAGE_HTML
    # fetch 的 rejection 先经过 friendlyError，再进入统一的错误展示
    assert "fetch(path, init).catch" in PAGE_HTML
    assert "friendlyError(error)" in PAGE_HTML
