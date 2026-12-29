"""桌面窗口套壳：服务就绪后开一个无地址栏的原生窗口，窗口一关就结束进程。

为什么不是"再开一个浏览器"：客户双击快捷方式后看到地址栏，就会去点后退、开新标签、
把地址发给别人；看板只绑回环、口令是一次性的，这些操作全都只会得到报错。
所以默认形态改成"原生窗口 + 固定标题"，窗口就是应用本身。

三条硬约束（对应 docs/S11-桌面窗口.md 的选型结论）：

- **WebView2 不可用不许弹错误**：直接回退默认浏览器，只记一条日志，功能不降级；
- **地址必须用启动器实际选中的端口**：端口会 +1 退让，写死 8720 会打开一个空页面；
- **窗口关闭 = 停止系统**：``webview.start()`` 会阻塞到最后一个窗口关闭，
  返回后启动器照常走 ``finally`` 停子进程，不留后台残留。

本模块不 import 业务代码，也不在 import 期碰 GUI：所有平台差异都通过参数注入，
这样 CI 里能用假模块断言窗口模式与降级路径（见 ``scripts/deploy/selftest_desktop.py``）。
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.request
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable

WINDOW_TITLE = "AI 自动开票系统 · 本机看板"
WINDOW_WIDTH = 1180
WINDOW_HEIGHT = 860
READY_TIMEOUT_SECONDS = 30.0
READY_INTERVAL_SECONDS = 0.25

BACKEND_WEBVIEW = "webview"
BACKEND_BROWSER = "browser"

#: WebView2 运行时的 EdgeUpdate 产品 GUID（微软官方文档给出的检测口径）
WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
#: 64 位 Windows 上要查的两处（每机器安装 / 每用户安装）；32 位只差 WOW6432Node
WEBVIEW2_REGISTRY_PATHS = (
    ("HKLM", rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"),
    ("HKCU", rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"),
)
UNKNOWN_VERSIONS = frozenset({"", "0.0.0.0"})

CONSOLE_KEEP = "keep"
CONSOLE_MINIMIZE = "minimize"
CONSOLE_HIDE = "hide"
CONSOLE_MODES = (CONSOLE_KEEP, CONSOLE_MINIMIZE, CONSOLE_HIDE)
SW_MINIMIZE = 6
SW_HIDE = 0


@dataclass(frozen=True)
class Backend:
    """窗口后端结论：``kind`` 是最终会用哪种，``reason`` 是给日志/自检看的人话。"""

    kind: str
    reason: str
    version: str = ""


@dataclass(frozen=True)
class WindowResult:
    """开窗结果：``browser`` 表示走了降级路径，进程要继续在后台守护。"""

    kind: str
    reason: str = ""


# ---------------------------------------------------------------------------
# WebView2 检测
# ---------------------------------------------------------------------------


def _default_registry_reader(hive: str, subkey: str) -> str | None:
    try:
        import winreg                                # 仅 Windows 有；非 Windows 直接放弃检测
    except ImportError:                              # pragma: no cover - Linux/macOS 构建机
        return None

    roots = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}
    root = roots.get(hive)
    if root is None:                                 # pragma: no cover - 常量写错才会到这
        return None
    for flags in (winreg.KEY_READ | winreg.KEY_WOW64_64KEY, winreg.KEY_READ):
        try:
            with winreg.OpenKey(root, subkey, 0, flags) as key:
                value, _ = winreg.QueryValueEx(key, "pv")
        except OSError:
            continue
        text = str(value or "").strip()
        if text:
            return text
    return None


def webview2_version(
    *,
    reader: Callable[[str, str], str | None] | None = None,
    windows: bool | None = None,
) -> str | None:
    """返回 WebView2 运行时版本；没装或版本是 ``0.0.0.0`` 时返回 ``None``。

    检测口径照微软文档：``pv`` 必须存在且大于 ``0.0.0.0``，每机器与每用户两处任一即可。
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return None
    reader = reader or _default_registry_reader
    for hive, subkey in WEBVIEW2_REGISTRY_PATHS:
        try:
            version = reader(hive, subkey)
        except OSError:                              # pragma: no cover - 注册表被策略挡住
            continue
        text = str(version or "").strip()
        if text and text not in UNKNOWN_VERSIONS:
            return text
    return None


def pywebview_available() -> bool:
    """只看包是否装进 site-packages，不 import（import 会拉 CLR，代价大且可能抛错）。"""
    import importlib.util

    try:
        return importlib.util.find_spec("webview") is not None
    except (ImportError, ValueError):                # pragma: no cover - 元数据损坏
        return False


def detect_backend(
    *,
    window_requested: bool = True,
    windows: bool | None = None,
    runtime: str | None = None,
    module_available: bool | None = None,
) -> Backend:
    """决定用原生窗口还是浏览器；任何"不确定"都倾向可用的那条路（浏览器）。"""
    if not window_requested:
        return Backend(BACKEND_BROWSER, "没有请求原生窗口（--no-window）")
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return Backend(BACKEND_BROWSER, "当前不是 Windows（开发/CI 环境）")
    if runtime is None:
        runtime = webview2_version(windows=True)
    if not runtime:
        return Backend(BACKEND_BROWSER, "这台机器没装 WebView2 运行时")
    if module_available is None:
        module_available = pywebview_available()
    if not module_available:
        return Backend(BACKEND_BROWSER, "安装包里没有 pywebview（依赖没装全）")
    return Backend(BACKEND_WEBVIEW, f"WebView2 {runtime}", runtime)


# ---------------------------------------------------------------------------
# 开窗与降级
# ---------------------------------------------------------------------------


def _open_browser(url: str, opener: Callable[[str], Any]) -> bool:
    try:
        return bool(opener(url))
    except Exception:                                # noqa: BLE001 - 打不开浏览器也不算致命
        return False


def run_window(
    url: str,
    *,
    title: str = WINDOW_TITLE,
    width: int = WINDOW_WIDTH,
    height: int = WINDOW_HEIGHT,
    backend: Backend | None = None,
    webview_module: Any = None,
    browser_open: Callable[[str], Any] | None = None,
    log: Callable[[str], None] | None = None,
    task: Callable[[Any], Any] | None = None,
) -> WindowResult:
    """开原生窗口（阻塞到窗口关闭）；不可用则回退浏览器并返回。

    ``task`` 交给 pywebview 在 GUI 起来后的后台线程里跑（启动器用它做子进程守护），
    这样守护循环与 GUI 各占一个线程，主线程始终留给 WinForms 消息循环。
    """
    log = log or (lambda text: None)
    opener = browser_open or webbrowser.open
    backend = backend or detect_backend()

    def fallback(reason: str) -> WindowResult:
        opened = _open_browser(url, opener)
        log(
            f"[窗口] 回退到默认浏览器：{reason}；地址 {url}"
            + ("" if opened else "（浏览器也没打开，请手动访问这个地址）")
        )
        return WindowResult(BACKEND_BROWSER, reason)

    if backend.kind != BACKEND_WEBVIEW:
        return fallback(backend.reason)

    module = webview_module
    if module is None:
        try:
            import webview as module                  # type: ignore[no-redef]
        except Exception as exc:                      # noqa: BLE001 - 缺依赖/CLR 起不来
            return fallback(f"pywebview 加载失败（{exc}）")

    try:
        window = module.create_window(
            title, url, width=int(width), height=int(height), text_select=True
        )
    except Exception as exc:                          # noqa: BLE001
        return fallback(f"窗口创建失败（{exc}）")

    try:
        if task is None:
            module.start(gui="edgechromium")
        else:
            module.start(gui="edgechromium", func=task, args=(window,))
    except Exception as exc:                          # noqa: BLE001
        return fallback(f"窗口启动失败（{exc}）")
    log(f"[窗口] 已打开「{title}」：{url}（关闭窗口即停止系统）")
    return WindowResult(BACKEND_WEBVIEW, backend.reason)


# ---------------------------------------------------------------------------
# 控制台窗口开关
# ---------------------------------------------------------------------------


def _default_console_show(command: int) -> bool:
    import ctypes                                    # pragma: no cover - 仅 Windows 有意义

    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if not hwnd:
            return False
        return bool(ctypes.windll.user32.ShowWindow(hwnd, command))
    except (AttributeError, OSError):                # pragma: no cover
        return False


def apply_console_mode(
    mode: str,
    *,
    show: Callable[[int], bool] | None = None,
    windows: bool | None = None,
) -> bool:
    """按 ``keep`` / ``minimize`` / ``hide`` 处理启动器自己的控制台窗口。

    返回是否真的动作了。``keep`` 与非 Windows 一律不动（开发时别把终端最小化了）。
    """
    if mode == CONSOLE_KEEP:
        return False
    if mode not in (CONSOLE_MINIMIZE, CONSOLE_HIDE):
        return False
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return False
    show = show or _default_console_show
    command = SW_MINIMIZE if mode == CONSOLE_MINIMIZE else SW_HIDE
    try:
        return bool(show(command))
    except Exception:                                # noqa: BLE001 - 收窗口失败不该影响启动
        return False


# ---------------------------------------------------------------------------
# 就绪探测
# ---------------------------------------------------------------------------


def _http_probe(url: str, *, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True                                  # 401/403 也说明服务已经在了
    except (urllib.error.URLError, OSError, ValueError):
        return False


def wait_until_ready(
    url: str,
    *,
    timeout: float = READY_TIMEOUT_SECONDS,
    interval: float = READY_INTERVAL_SECONDS,
    probe: Callable[[str], bool] | None = None,
) -> bool:
    """等服务真的开始应答再开窗；超时返回 ``False``，由调用方决定降级或继续等。"""
    check = probe or _http_probe
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if check(url):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(max(0.01, interval))


def console_url(port: int, host: str = "127.0.0.1") -> str:
    """窗口要加载的地址：端口必须是启动器实际选中的那个（会 +1 退让）。"""
    return f"http://{host}:{int(port)}/"
