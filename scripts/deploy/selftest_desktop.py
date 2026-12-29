"""桌面窗口套壳的离线自检：CI 里断言"窗口模式能初始化"和"降级路径可达"。

为什么单独一个脚本，而不是只靠 pytest：

- pytest 里跑的是单测，覆盖的是函数；这个脚本从**启动器视角**把开窗流程完整走一遍
  （检测 → 等就绪 → 开窗 → 关窗收尾），并打印每一步的结论，出事时人能直接看懂；
- 结果只有一个：退出码 0 = 全过，非 0 = 有断言失败。CI 不需要解析输出。

```
python scripts/deploy/selftest_desktop.py        # 本地/流水线都能跑，不需要 Windows
python scripts/deploy/selftest_desktop.py --json # 给流水线留档
```

真实的 Windows 侧（WebView2 版本、真窗口、关窗后进程回收）无法在这里证明，
脚本最后会打印当前机器的真实探测结论，并明确说"真机仍要人工验收"。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:                   # 允许直接 python scripts/deploy/...
    sys.path.insert(0, str(REPO_ROOT))

from app.deploy import desktop                        # noqa: E402 - 依赖上面的 sys.path 补丁


class Checker:
    def __init__(self) -> None:
        self.results: list[dict[str, str]] = []

    def check(self, name: str, fn) -> None:            # noqa: ANN001
        try:
            detail = fn() or ""
            self.results.append({"name": name, "status": "ok", "detail": str(detail)})
        except AssertionError as exc:
            self.results.append({"name": name, "status": "fail", "detail": str(exc)})
        except Exception as exc:                       # noqa: BLE001 - 自检要把异常变成结论
            self.results.append(
                {"name": name, "status": "fail", "detail": f"{type(exc).__name__}: {exc}"}
            )

    @property
    def failed(self) -> list[dict[str, str]]:
        return [item for item in self.results if item["status"] != "ok"]


# ---------------------------------------------------------------------------
# 假 pywebview：只实现启动器真正用到的三个方法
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

    def create_window(self, title, url=None, **kwargs):  # noqa: ANN001
        if self.fail_on == "create":
            raise RuntimeError("模拟：WebView2 初始化失败")
        window = FakeWindow()
        self.created.append({"title": title, "url": url, "kwargs": kwargs, "window": window})
        return window

    def start(self, **kwargs):  # noqa: ANN003
        if self.fail_on == "start":
            raise RuntimeError("模拟：WinForms 消息循环起不来")
        self.started.append(kwargs)
        func = kwargs.get("func")
        if func is not None:
            func(*kwargs.get("args", ()))


class _OkHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:                         # noqa: N802
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args) -> None:             # noqa: ANN002
        pass


# ---------------------------------------------------------------------------
# 断言
# ---------------------------------------------------------------------------


def window_backend() -> desktop.Backend:
    return desktop.Backend(desktop.BACKEND_WEBVIEW, "WebView2 130.0.0.0（模拟）")


def check_backend_choice() -> str:
    chosen = desktop.detect_backend(windows=True, runtime="130.0.0.0", module_available=True)
    assert chosen.kind == desktop.BACKEND_WEBVIEW, f"有运行时却没用窗口：{chosen}"
    missing = desktop.detect_backend(windows=True, runtime=None, module_available=True)
    assert missing.kind == desktop.BACKEND_BROWSER, "没有 WebView2 时必须降级"
    assert "WebView2" in missing.reason, f"降级原因不够具体：{missing.reason}"
    return f"{chosen.kind} / 降级原因：{missing.reason}"


def check_window_initializes() -> str:
    fake = FakeWebview()
    order: list[str] = []
    create = fake.create_window

    def create_and_record(title, url=None, **kwargs):  # noqa: ANN001
        order.append("create")
        return create(title, url, **kwargs)

    fake.create_window = create_and_record        # type: ignore[method-assign]
    url = desktop.console_url(8791)              # 端口退让后的实际端口
    result = desktop.run_window(
        url,
        backend=window_backend(),
        webview_module=fake,
        browser_open=lambda _url: False,
        log=lambda _text: None,
        task=lambda window: order.append("task"),
    )
    assert result.kind == desktop.BACKEND_WEBVIEW, f"窗口模式没起来：{result}"
    created = fake.created[0]
    assert created["title"] == desktop.WINDOW_TITLE, f"标题不固定：{created['title']}"
    assert created["url"] == url == "http://127.0.0.1:8791/", f"加载地址不是实际端口：{created['url']}"
    assert fake.started[0].get("gui") == "edgechromium", "没指定 edgechromium 内核"
    assert order == ["create", "task"], f"任务应当在 GUI 起来之后才跑：{order}"
    return f"标题「{created['title']}」地址 {created['url']}"


def check_fallback_without_runtime() -> str:
    opened: list[str] = []
    logs: list[str] = []
    url = desktop.console_url(8792)
    result = desktop.run_window(
        url,
        backend=desktop.Backend(desktop.BACKEND_BROWSER, "这台机器没装 WebView2 运行时"),
        browser_open=lambda target: opened.append(target) or True,
        log=logs.append,
    )
    assert result.kind == desktop.BACKEND_BROWSER, f"应当降级：{result}"
    assert opened == [url], f"浏览器没拿到正确地址：{opened}"
    assert logs and "回退" in logs[0], f"没写降级日志：{logs}"
    return "无 WebView2 → 浏览器打开同一个地址 + 一条日志"


def check_fallback_when_window_breaks() -> str:
    opened: list[str] = []
    for fail_on in ("create", "start"):
        result = desktop.run_window(
            desktop.console_url(8793),
            backend=window_backend(),
            webview_module=FakeWebview(fail_on=fail_on),
            browser_open=lambda target: opened.append(target) or True,
            log=lambda _text: None,
        )
        assert result.kind == desktop.BACKEND_BROWSER, f"{fail_on} 失败时应当降级"
    assert len(opened) == 2, f"两次降级都应打开浏览器：{opened}"
    return "创建失败 / 启动失败都不会抛错，都回退浏览器"


def check_ready_probe() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = desktop.console_url(server.server_address[1])
        assert desktop.wait_until_ready(url, timeout=5), "服务在跑却探测不到"
    finally:
        server.shutdown()
        server.server_close()
    port = server.server_address[1]
    started = time.monotonic()
    assert not desktop.wait_until_ready(desktop.console_url(port), timeout=0.3, interval=0.05)
    assert time.monotonic() - started < 5, "超时不该拖太久"
    return "有服务 → 就绪；端口关了 → 按超时返回 False"


def check_console_switch() -> str:
    calls: list[int] = []

    def show(command: int) -> bool:
        calls.append(command)
        return True

    desktop.apply_console_mode("minimize", show=show, windows=True)
    desktop.apply_console_mode("hide", show=show, windows=True)
    desktop.apply_console_mode("keep", show=show, windows=True)
    assert calls == [desktop.SW_MINIMIZE, desktop.SW_HIDE], f"控制台开关没按预期调用：{calls}"
    return "minimize → SW_MINIMIZE，hide → SW_HIDE，keep 不动"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="桌面窗口套壳自检（离线可跑）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（流水线留档用）")
    args = parser.parse_args(argv)

    checker = Checker()
    checker.check("后端选型：有 WebView2 用窗口，没有就降级", check_backend_choice)
    checker.check("窗口可初始化：标题固定、地址用实际端口、任务在 GUI 之后", check_window_initializes)
    checker.check("降级路径可达：无 WebView2 时用默认浏览器", check_fallback_without_runtime)
    checker.check("降级路径可达：窗口创建/启动失败也不抛错", check_fallback_when_window_breaks)
    checker.check("就绪探测：服务起来才开窗", check_ready_probe)
    checker.check("控制台开关：minimize / hide / keep", check_console_switch)

    actual = desktop.detect_backend()
    summary = {
        "ok": not checker.failed,
        "checks": checker.results,
        "this_machine": {"backend": actual.kind, "reason": actual.reason},
        "note": "真实窗口、WebView2 版本与关窗后进程回收仍需 Windows 真机验收（docs/S11-桌面窗口.md §7）",
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print("AI 自动开票系统 · 桌面窗口自检")
        print("")
        for item in checker.results:
            mark = "[OK]" if item["status"] == "ok" else "[X]"
            print(f"{mark} {item['name']}")
            if item["detail"]:
                print(f"     {item['detail']}")
        print("")
        print(f"本机实际结论：{actual.kind}（{actual.reason}）")
        print(summary["note"])
        print("")
        print(f"共 {len(checker.results)} 项：{len(checker.results) - len(checker.failed)} 通过，"
              f"{len(checker.failed)} 失败")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
