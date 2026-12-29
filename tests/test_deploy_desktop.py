"""桌面窗口套壳的单测：WebView2 检测、开窗参数、降级路径、控制台开关、就绪探测。

不依赖 Windows、不依赖 pywebview 真装：真假模块都靠参数注入，
所以 CI 里能断言"窗口模式可初始化"和"降级路径可达"这两件最关键的事。
"""

from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.deploy import desktop, doctor, launcher, paths


# ---------------------------------------------------------------------------
# 假 pywebview：只实现我们真正调用的三个方法
# ---------------------------------------------------------------------------


class FakeWindow:
    def __init__(self) -> None:
        self.destroyed = False

    def destroy(self) -> None:
        self.destroyed = True


class FakeWebview:
    def __init__(self, *, fail_on: str | None = None) -> None:
        self.fail_on = fail_on
        self.created: list[dict] = []
        self.started: list[dict] = []

    def create_window(self, title, url=None, **kwargs):  # noqa: ANN001 - 对齐 pywebview 签名
        if self.fail_on == "create":
            raise RuntimeError("no webview2 runtime")
        window = FakeWindow()
        self.created.append({"title": title, "url": url, "kwargs": kwargs, "window": window})
        return window

    def start(self, **kwargs):  # noqa: ANN003
        if self.fail_on == "start":
            raise RuntimeError("winforms 加载失败")
        self.started.append(kwargs)
        func = kwargs.get("func")
        if func is not None:
            func(*kwargs.get("args", ()))


def webview_backend() -> desktop.Backend:
    return desktop.Backend(desktop.BACKEND_WEBVIEW, "WebView2 130.0.0.0")


# ---------------------------------------------------------------------------
# WebView2 运行时检测
# ---------------------------------------------------------------------------


def test_webview2_version_reads_either_registry_hive():
    def reader(hive: str, subkey: str) -> str | None:
        if hive == "HKCU" and "EdgeUpdate" in subkey:
            return "130.0.2849.68"
        return None

    assert desktop.webview2_version(reader=reader, windows=True) == "130.0.2849.68"


def test_webview2_version_ignores_zero_and_blank():
    def reader(hive: str, subkey: str) -> str | None:
        return "0.0.0.0" if hive == "HKLM" else ""

    assert desktop.webview2_version(reader=reader, windows=True) is None
    assert desktop.webview2_version(reader=reader, windows=False) is None


def test_webview2_version_survives_registry_errors():
    def reader(hive: str, subkey: str) -> str | None:
        raise OSError("拒绝访问")

    assert desktop.webview2_version(reader=reader, windows=True) is None


# ---------------------------------------------------------------------------
# 后端选型
# ---------------------------------------------------------------------------


def test_detect_backend_prefers_native_window():
    backend = desktop.detect_backend(
        windows=True, runtime="130.0.2849.68", module_available=True
    )
    assert backend.kind == desktop.BACKEND_WEBVIEW
    assert "130.0.2849.68" in backend.reason


@pytest.mark.parametrize(
    ("kwargs", "keyword"),
    [
        ({"windows": False}, "不是 Windows"),
        ({"windows": True, "runtime": None}, "WebView2"),
        ({"windows": True, "runtime": "130.0", "module_available": False}, "pywebview"),
        ({"window_requested": False}, "--no-window"),
    ],
)
def test_detect_backend_falls_back_to_browser(kwargs, keyword):
    backend = desktop.detect_backend(**kwargs)
    assert backend.kind == desktop.BACKEND_BROWSER
    assert keyword in backend.reason


# ---------------------------------------------------------------------------
# 开窗：参数、标题、关闭即结束
# ---------------------------------------------------------------------------


def test_run_window_uses_actual_port_and_fixed_title():
    fake = FakeWebview()
    port = 8791                       # 端口退让后的实际端口，不是默认 8720
    url = desktop.console_url(port)
    seen: list[object] = []

    result = desktop.run_window(
        url,
        backend=webview_backend(),
        webview_module=fake,
        browser_open=lambda _url: pytest.fail("不该回退浏览器"),
        log=lambda text: seen.append(text),
        task=lambda window: seen.append(window),
    )

    assert result.kind == desktop.BACKEND_WEBVIEW
    assert fake.created[0]["title"] == desktop.WINDOW_TITLE
    assert fake.created[0]["url"] == "http://127.0.0.1:8791/"
    assert fake.created[0]["kwargs"]["width"] > 0
    # gui 固定 edgechromium：别退到 mshtml（老 IE 内核，看板用不了）
    assert fake.started[0]["gui"] == "edgechromium"
    # 任务拿到的是同一个窗口对象：关窗后由它负责收尾
    assert any(isinstance(item, FakeWindow) for item in seen)


def test_run_window_task_runs_after_gui_start():
    fake = FakeWebview()
    order: list[str] = []
    fake_create = fake.create_window

    def create_and_record(title, url=None, **kwargs):  # noqa: ANN001
        order.append("create")
        return fake_create(title, url, **kwargs)

    fake.create_window = create_and_record  # type: ignore[method-assign]

    desktop.run_window(
        "http://127.0.0.1:8790/",
        backend=webview_backend(),
        webview_module=fake,
        task=lambda _window: order.append("task"),
    )
    assert order == ["create", "task"]


def test_run_window_falls_back_to_browser_without_runtime():
    opened: list[str] = []
    logs: list[str] = []
    result = desktop.run_window(
        "http://127.0.0.1:8790/",
        backend=desktop.Backend(desktop.BACKEND_BROWSER, "这台机器没装 WebView2 运行时"),
        webview_module=FakeWebview(),
        browser_open=lambda url: opened.append(url) or True,
        log=logs.append,
    )
    assert result.kind == desktop.BACKEND_BROWSER
    assert opened == ["http://127.0.0.1:8790/"]
    assert any("回退" in line or "默认浏览器" in line for line in logs)


def test_run_window_falls_back_when_start_raises():
    opened: list[str] = []
    logs: list[str] = []
    result = desktop.run_window(
        "http://127.0.0.1:8792/",
        backend=webview_backend(),
        webview_module=FakeWebview(fail_on="start"),
        browser_open=lambda url: opened.append(url) or True,
        log=logs.append,
    )
    assert result.kind == desktop.BACKEND_BROWSER
    assert opened == ["http://127.0.0.1:8792/"]
    assert logs and "回退" in logs[0]


def test_run_window_falls_back_when_create_raises():
    opened: list[str] = []
    result = desktop.run_window(
        "http://127.0.0.1:8792/",
        backend=webview_backend(),
        webview_module=FakeWebview(fail_on="create"),
        browser_open=lambda url: opened.append(url) or True,
        log=lambda _text: None,
    )
    assert result.kind == desktop.BACKEND_BROWSER
    assert opened


def test_run_window_never_raises_when_browser_also_fails():
    def boom(_url: str) -> bool:
        raise OSError("没有默认浏览器")

    result = desktop.run_window(
        "http://127.0.0.1:8792/",
        backend=desktop.Backend(desktop.BACKEND_BROWSER, "没装 WebView2"),
        browser_open=boom,
        log=lambda _text: None,
    )
    assert result.kind == desktop.BACKEND_BROWSER


# ---------------------------------------------------------------------------
# 控制台窗口开关
# ---------------------------------------------------------------------------


def test_apply_console_mode_calls_show_window():
    calls: list[int] = []

    def show(command: int) -> bool:
        calls.append(command)
        return True

    assert desktop.apply_console_mode("minimize", show=show, windows=True) is True
    assert desktop.apply_console_mode("hide", show=show, windows=True) is True
    assert calls == [desktop.SW_MINIMIZE, desktop.SW_HIDE]


def test_apply_console_mode_keep_and_non_windows_do_nothing():
    calls: list[int] = []

    def show(command: int) -> bool:
        calls.append(command)
        return True

    assert desktop.apply_console_mode("keep", show=show, windows=True) is False
    assert desktop.apply_console_mode("minimize", show=show, windows=False) is False
    assert desktop.apply_console_mode("nonsense", show=show, windows=True) is False
    assert calls == []


def test_apply_console_mode_survives_failures():
    def boom(_command: int) -> bool:
        raise OSError("没有控制台")

    assert desktop.apply_console_mode("minimize", show=boom, windows=True) is False


# ---------------------------------------------------------------------------
# 就绪探测
# ---------------------------------------------------------------------------


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:                        # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:            # noqa: ANN002 - 静音
        pass


def test_wait_until_ready_against_real_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = desktop.console_url(server.server_address[1])
        assert desktop.wait_until_ready(url, timeout=5) is True
    finally:
        server.shutdown()
        server.server_close()


def test_wait_until_ready_times_out_when_nothing_listens():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    started = time.monotonic()
    assert desktop.wait_until_ready(desktop.console_url(port), timeout=0.3, interval=0.05) is False
    assert time.monotonic() - started < 5


# ---------------------------------------------------------------------------
# 与启动器的接线
# ---------------------------------------------------------------------------


def test_ui_mode_mapping():
    assert launcher.ui_mode(open_browser=False, window=True) == launcher.UI_NONE
    assert launcher.ui_mode(open_browser=True, window=True) == launcher.UI_WINDOW
    assert launcher.ui_mode(open_browser=True, window=False) == launcher.UI_BROWSER


def test_cli_flags_reach_run(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run(**kwargs):  # noqa: ANN003
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(launcher, "run", fake_run)
    assert launcher.main(["--no-window", "--console", "keep", "--root", "/tmp/x"]) == 0
    assert captured["window"] is False
    assert captured["console_mode"] == desktop.CONSOLE_KEEP
    assert captured["open_browser"] is True


class _DeadProc:
    returncode = 1

    def poll(self):  # noqa: ANN201
        return 1

    def terminate(self) -> None:
        pass


def test_supervise_gives_up_after_three_crashes(tmp_path, capsys):
    service = launcher.Service("wecom", "长连接（企微）", [], proc=_DeadProc(), restarts=3)
    service.started_at = time.time()
    code = launcher.supervise(
        [service], env={}, log_dir=tmp_path, cwd=tmp_path, stopping=threading.Event()
    )
    assert code == launcher.EXIT_ENV
    assert "已停止重试" in capsys.readouterr().out


def test_supervise_returns_immediately_when_stopping(tmp_path):
    stopping = threading.Event()
    stopping.set()
    service = launcher.Service("console", "看板（本机）", [])
    assert (
        launcher.supervise([service], env={}, log_dir=tmp_path, cwd=tmp_path, stopping=stopping)
        == launcher.EXIT_OK
    )


# ---------------------------------------------------------------------------
# 自检项
# ---------------------------------------------------------------------------


def test_doctor_check_desktop_pass_and_warn():
    ok = doctor.check_desktop(windows=True, runtime="130.0.2849.68", module_available=True)
    assert ok.status == doctor.PASS
    warn = doctor.check_desktop(windows=True, runtime=None, module_available=True)
    assert warn.status == doctor.WARN
    assert warn.exit_code == doctor.EXIT_ENV
    assert "浏览器" in warn.detail


# ---------------------------------------------------------------------------
# 启动器整体接线：开窗 → 关窗 → 收子进程
# ---------------------------------------------------------------------------


def make_installed_root(tmp_path):
    root = tmp_path / "root"
    data = tmp_path / "data"
    (root / "versions" / "1.0.0").mkdir(parents=True)
    (root / "current.txt").write_text("1.0.0\n", encoding="utf-8")
    (data / "config").mkdir(parents=True)
    (data / "config" / "config.json").write_text("{}", encoding="utf-8")
    (data / "config" / "config.key").write_text("00" * 32 + "\n", encoding="ascii")
    return root, data


def patch_launcher_deps(monkeypatch):
    """把"真进程 / 真迁移 / 真窗口"换成可断言的替身，只验证接线顺序。"""
    started: list[launcher.Service] = []
    stopped: list[str] = []
    monkeypatch.setattr(launcher, "build_python", lambda root, version: Path("/bin/true"))
    monkeypatch.setattr(launcher, "run_migrate", lambda **kwargs: (0, ""))
    monkeypatch.setattr(launcher, "start", lambda service, **kwargs: started.append(service))
    monkeypatch.setattr(launcher, "stop", lambda service: stopped.append(service.name))
    monkeypatch.setattr(desktop, "wait_until_ready", lambda url, **kwargs: True)
    return started, stopped


def test_window_mode_opens_actual_port_and_stops_on_close(tmp_path, monkeypatch):
    root, data = make_installed_root(tmp_path)
    started, stopped = patch_launcher_deps(monkeypatch)
    seen: dict[str, object] = {}

    def fake_run_window(url, **kwargs):  # noqa: ANN001
        seen["url"] = url
        seen["task"] = kwargs.get("task")
        # 模拟用户马上关窗：start() 立刻返回
        return desktop.WindowResult(desktop.BACKEND_WEBVIEW, "WebView2 130.0")

    monkeypatch.setattr(desktop, "run_window", fake_run_window)

    code = launcher.run(root=root, data_override=data, window=True, console_mode="hide")

    assert code == launcher.EXIT_OK
    expected_port = launcher.pick_port(paths.console_port(root))
    assert seen["url"] == f"http://127.0.0.1:{expected_port}/"
    assert seen["task"] is not None                   # 守护任务交给了 GUI 线程
    assert [item.name for item in started] == ["wecom", "console"]
    # 窗口模式：看板进程不许自己再开浏览器，否则和窗口抢焦点
    assert "--no-open-browser" in started[1].args
    # 关窗后两个子进程都被回收，不留后台
    assert stopped == ["wecom", "console"]


def test_browser_fallback_keeps_daemon_running(tmp_path, monkeypatch, capsys):
    root, data = make_installed_root(tmp_path)
    patch_launcher_deps(monkeypatch)
    monkeypatch.setattr(
        desktop,
        "run_window",
        lambda url, **kwargs: desktop.WindowResult(desktop.BACKEND_BROWSER, "没装 WebView2"),
    )
    monkeypatch.setattr(launcher, "supervise", lambda *args, **kwargs: launcher.EXIT_OK)

    code = launcher.run(root=root, data_override=data, window=True)

    assert code == launcher.EXIT_OK
    output = capsys.readouterr().out
    assert "已回退到默认浏览器" in output
    log_dir = paths.logs_dir(data)
    launcher_log = next(log_dir.glob("launcher-*.log"))
    assert "回退" in launcher_log.read_text(encoding="utf-8")
