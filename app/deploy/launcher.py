"""桌面启动器：一次拉起长连接与看板两个子进程，并负责"别把客户扔在报错里"。

职责边界：只管进程、端口、日志、窗口，不碰业务逻辑（不 import app.main）。

- 单实例：``launcher.lock`` 文件锁（Windows ``msvcrt.locking`` / POSIX ``flock``）；
  重复双击不开第二个进程，直接把看板地址丢给窗口或浏览器并提示"已在运行"；
- 端口：先试 ``install-state.json`` 里记录的端口，被占就按 +1 往后找；
  换过端口会明确告诉用户，并写回 state（下次还用新的）；
- 窗口：服务**真的开始应答之后**才开无地址栏的原生窗口（``app.deploy.desktop``），
  地址取实际选中的端口；WebView2 不可用就回退默认浏览器 + 一条日志，不弹错误；
  窗口关闭 = 停止系统（子进程全部回收，不留后台）；
- 控制台：``--console keep|minimize|hide``，默认最小化——出问题时还能从任务栏翻出日志；
- 崩溃：子进程退出后按 3s / 10s / 30s 退避重启；连续 3 次仍失败就停手，
  打印三条人话自查与日志路径，不再无限重启刷日志；
- 日志：两个子进程的 stdout/stderr 落 ``data/logs/<name>-YYYYMMDD.log``，
  5MB × 5 轮转；控制台同时回显，前缀 ``[wecom]`` / ``[console]``；启动器自己一行一记落
  ``launcher-YYYYMMDD.log``（窗口降级这类事只在启动器视角里看得到）；
- 退出：关窗口 / Ctrl+C / SIGTERM → 先 terminate，10 秒没退再 kill，避免 SQLite WAL 留半截。
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO

from app.deploy import desktop, paths

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_ENV = 3

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP = 5
BACKOFF_SECONDS = (3, 10, 30)
STABLE_SECONDS = 120
STOP_TIMEOUT_SECONDS = 10
CONFIG_NAME = "config.json"
KEY_NAME = "config.key"


class StartupError(Exception):
    def __init__(self, message: str, fix: str, exit_code: int = EXIT_ENV) -> None:
        self.message = message
        self.fix = fix
        self.exit_code = exit_code
        super().__init__(message)


# ---------------------------------------------------------------------------
# 单实例
# ---------------------------------------------------------------------------


class LauncherLock:
    """同一台机器只允许一个启动器；第二个实例只负责把浏览器打开。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return False
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\n")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"pid={os.getpid()}\n".encode("utf-8"))
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ---------------------------------------------------------------------------
# 端口与日志
# ---------------------------------------------------------------------------


def port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(preferred: int, *, host: str = "127.0.0.1", span: int = 80) -> int:
    for candidate in range(preferred, min(preferred + span, 65536)):
        if port_free(candidate, host):
            return candidate
    raise StartupError(
        f"{preferred}–{min(preferred + span, 65535)} 之间的端口都被占用了",
        "关掉占用端口的程序，或在 data\\install-state.json 里把 console_port 改成一个空闲端口。",
    )


def today_log_path(log_dir: Path, name: str) -> Path:
    return Path(log_dir) / f"{name}-{datetime.now().strftime('%Y%m%d')}.log"


class RotatingSink:
    """按大小轮转的日志写入器：``x.log`` → ``x.log.1`` … ``x.log.5``。"""

    def __init__(self, path: Path, *, max_bytes: int = LOG_MAX_BYTES, keep: int = LOG_KEEP) -> None:
        self.path = Path(path)
        self.max_bytes = max_bytes
        self.keep = keep
        self._lock = threading.Lock()
        self._handle: IO[bytes] | None = None
        self._size = 0
        self._open()

    def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("ab")
        try:
            self._size = self.path.stat().st_size
        except OSError:
            self._size = 0

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._handle is None:
                return
            if self._size and self._size + len(data) > self.max_bytes:
                self._rotate()
            self._handle.write(data)
            self._handle.flush()
            self._size += len(data)

    def _rotate(self) -> None:
        assert self._handle is not None
        self._handle.close()
        for index in range(self.keep - 1, 0, -1):
            source = self.path.with_name(f"{self.path.name}.{index}")
            target = self.path.with_name(f"{self.path.name}.{index + 1}")
            if source.exists():
                os.replace(source, target)
        if self.path.exists():
            os.replace(self.path, self.path.with_name(f"{self.path.name}.1"))
        self._open()

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                self._handle.close()
                self._handle = None


# ---------------------------------------------------------------------------
# 子进程
# ---------------------------------------------------------------------------


@dataclass
class Service:
    name: str
    label: str
    args: list[str]
    proc: subprocess.Popen | None = None
    restarts: int = 0
    started_at: float = 0.0
    next_start: float = 0.0
    failed: bool = False
    sink: RotatingSink | None = None
    thread: threading.Thread | None = None


def build_python(root: Path, version: str) -> Path:
    base = paths.python_dir(root, version)
    for name in ("python.exe", "python"):
        candidate = base / name
        if candidate.is_file():
            return candidate
    raise StartupError(
        f"找不到 Python 运行时：{base}",
        "安装目录可能被误删；重新运行安装包（同版本会修复缺失文件，不动数据）。",
    )


def build_services(
    *,
    python: Path,
    data: Path,
    port: int,
    open_browser: bool,
) -> list[Service]:
    config = paths.config_dir(data) / CONFIG_NAME
    key = paths.config_dir(data) / KEY_NAME
    base = [str(python), "-m"]
    wecom = [
        *base,
        "app.cli",
        "serve-wecom",
        "--config",
        str(config),
        "--key-file",
        str(key),
        "--lock-file",
        str(paths.logs_dir(data) / "wecom-ingress.lock"),
    ]
    console = [
        *base,
        "app.cli",
        "serve-console",
        "--config",
        str(config),
        "--key-file",
        str(key),
        "--port",
        str(port),
        "--token-file",
        str(data / "console-token.txt"),
    ]
    console.append("--open-browser" if open_browser else "--no-open-browser")
    return [
        Service("wecom", "长连接（企微）", wecom),
        Service("console", "看板（本机）", console),
    ]


def run_migrate(
    *, python: Path, src: Path, config: Path, key: Path, env: dict[str, str]
) -> tuple[int, str]:
    """看板要求运行库已存在，所以启动前先跑一次 migrate（幂等）。

    这一步同时把"配置/库坏了"提前暴露出来，避免两个子进程互相等对方建库。
    """
    command = [
        str(python),
        "-m",
        "app.cli",
        "migrate",
        "--config",
        str(config),
        "--key-file",
        str(key),
    ]
    try:
        result = subprocess.run(
            command,
            cwd=str(src),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return EXIT_ENV, f"{exc}"
    return result.returncode, ((result.stdout or "") + (result.stderr or "")).strip()


TOKEN_LINE_RE = re.compile(r"(一次性口令：)\s*\S+")


def redact_for_log(text: str) -> str:
    """看板口令是"一次性"的，落盘到 logs 就变成长期凭据了；进日志前必须打码。"""
    return TOKEN_LINE_RE.sub(r"\1***", text)


def _pump(service: Service, stream, console_prefix: str) -> None:
    try:
        for line in iter(stream.readline, b""):
            text = line.decode("utf-8", "replace")
            if service.sink is not None:
                service.sink.write(redact_for_log(text).encode("utf-8"))
            try:
                sys.stdout.write(console_prefix + text)
                sys.stdout.flush()
            except (OSError, ValueError):
                pass
    except (OSError, ValueError):
        return
    finally:
        try:
            stream.close()
        except OSError:
            pass


def start(service: Service, *, env: dict[str, str], log_dir: Path, cwd: Path, open_browser: bool) -> None:
    if service.name == "console" and not open_browser:
        service.args = [item for item in service.args if item != "--open-browser"]
        if "--no-open-browser" not in service.args:
            service.args.append("--no-open-browser")
    service.sink = RotatingSink(today_log_path(log_dir, service.name))
    print(f"[启动] {service.label}")
    service.proc = subprocess.Popen(
        service.args,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    service.started_at = time.time()
    service.thread = threading.Thread(
        target=_pump,
        args=(service, service.proc.stdout, f"[{service.name}] "),
        daemon=True,
    )
    service.thread.start()


def stop(service: Service) -> None:
    proc = service.proc
    if proc is None or proc.poll() is not None:
        return
    print(f"[停止] {service.label}")
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        print(f"[!] {service.label} 10 秒内没退出，强制结束")
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def backoff_delay(restarts: int) -> int | None:
    """第 1/2/3 次崩溃后分别等 3/10/30 秒；第 4 次返回 None（不再重启）。"""
    if restarts <= 0:
        return 0
    if restarts > len(BACKOFF_SECONDS):
        return None
    return BACKOFF_SECONDS[restarts - 1]


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------


def _human_failure(services: list[Service], log_dir: Path) -> None:
    failed = [item for item in services if item.failed]
    print("")
    print("[X] 有服务反复起不来，已停止重试。")
    for item in failed:
        print(f"    起不来的是：{item.label}（连续 {item.restarts} 次）")
    print("")
    print("  请按顺序自查：")
    print("    1) 配置是否填全：双击 bin\\setup-config.cmd 重新配置")
    print("    2) 能不能上网：浏览器打开 https://open.work.weixin.qq.com 试试")
    print("    3) 柠檬云 CLI 路径是否还在：双击 bin\\doctor.cmd 看 [X] 项")
    print(f"  日志目录：{log_dir}（把这个目录整个发给服务商）")
    print("")


def _destroy_window(window) -> None:
    """窗口由守护线程关掉时用；关不掉也不该影响退出流程。"""
    if window is None:
        return
    try:
        window.destroy()
    except Exception:                                # noqa: BLE001 - 窗口可能已被用户关掉
        pass


def supervise(
    services: list[Service],
    *,
    env: dict[str, str],
    log_dir: Path,
    cwd: Path,
    stopping: threading.Event,
) -> int:
    """守护循环：崩溃退避重启；连续 3 次起不来就停手并返回 ``EXIT_ENV``。

    被搬到独立线程/独立回调里，是因为窗口模式下主线程必须留给 GUI 消息循环。
    """
    while not stopping.is_set():
        now = time.time()
        for service in services:
            if service.failed:
                continue
            proc = service.proc
            if proc is None or proc.poll() is None:
                continue
            code = proc.returncode
            uptime = now - service.started_at
            if uptime >= STABLE_SECONDS:
                service.restarts = 0
            service.restarts += 1
            delay = backoff_delay(service.restarts)
            if delay is None:
                service.failed = True
                service.proc = None
                continue
            service.next_start = now + delay
            print(
                f"[!] {service.label} 意外退出（代码 {code}），"
                f"{delay} 秒后第 {service.restarts} 次重启"
            )
            service.proc = None
        if all(item.failed for item in services):
            _human_failure(services, log_dir)
            return EXIT_ENV
        for service in services:
            if service.failed or service.proc is not None or service.next_start == 0:
                continue
            if time.time() >= service.next_start:
                service.next_start = 0
                # 重启时不再抢浏览器焦点：用户已经开过看板了
                start(service, env=env, log_dir=log_dir, cwd=cwd, open_browser=False)
        stopping.wait(1)
    return EXIT_OK


UI_NONE = "none"
UI_WINDOW = "window"
UI_BROWSER = "browser"


def ui_mode(*, open_browser: bool, window: bool) -> str:
    if not open_browser:
        return UI_NONE
    return UI_WINDOW if window else UI_BROWSER


def run(
    *,
    root: Path | None = None,
    data_override: Path | None = None,
    open_browser: bool = True,
    window: bool = True,
    console_mode: str = desktop.CONSOLE_MINIMIZE,
    once: bool = False,
) -> int:
    root = Path(root) if root else paths.default_install_root()
    data = paths.data_dir(root, data_override)
    log_dir = paths.logs_dir(data)
    version = paths.read_current(root)
    ui = ui_mode(open_browser=open_browser, window=window)
    lock = LauncherLock(root / "launcher.lock")
    if not lock.acquire():
        url = desktop.console_url(paths.console_port(root))
        print(f"系统已经在运行了，已为你打开看板：{url}")
        print("（如果没反应，等两秒再双击一次；重复双击不会启动第二个进程。）")
        if ui != UI_NONE:
            if ui == UI_WINDOW:
                # 第二实例只当窗口外壳：关掉窗口就退，不影响正在运行的系统
                desktop.run_window(url, log=print)
            else:
                webbrowser.open(url)
        return EXIT_OK

    def _on_term(signum, frame):  # noqa: ANN001 - 标准信号签名
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):  # 非主线程/不支持的平台：忽略
        pass

    services: list[Service] = []
    stopping = threading.Event()
    exits = {"code": EXIT_OK}
    launcher_sink = RotatingSink(today_log_path(log_dir, "launcher"))

    def log(text: str) -> None:
        """启动器自己的日志：既回显也留档（窗口降级只在这里能看到）。"""
        print(text)
        launcher_sink.write((text + "\n").encode("utf-8"))

    def guardian(window=None) -> int:
        """窗口模式下的守护任务：GUI 起在别的线程，这里跑子进程守护。"""
        try:
            code = supervise(
                services, env=env, log_dir=log_dir, cwd=src, stopping=stopping
            )
        except Exception:                            # noqa: BLE001 - 守护线程不能把进程带崩
            log("[X] 守护循环异常退出，正在停止系统；详细原因见上面的输出与 data\\logs")
            code = EXIT_ENV
        exits["code"] = code
        stopping.set()
        _destroy_window(window)
        return code

    try:
        if not version:
            raise StartupError(
                f"{root} 下没有 current.txt，看起来没有安装完整",
                "重新运行安装包 setup.cmd（同版本会修复缺失文件，不动数据）。",
            )
        config = paths.config_dir(data) / CONFIG_NAME
        if not config.is_file():
            raise StartupError(
                f"还没有配置：{config}",
                "先双击 bin\\setup-config.cmd 完成首次配置（企业 ID、机器人 Secret、模型 Key、柠檬云 Key）。",
                EXIT_CONFIG,
            )
        python = build_python(root, version)
        src = paths.src_dir(root, version)
        preferred = paths.console_port(root)
        port = pick_port(preferred)
        if port != preferred:
            print(f"[!] 端口 {preferred} 被别的程序占用，看板改用 {port}")
            paths.write_state(root, {"console_port": port})

        env = dict(os.environ)
        env["AIINVOICE_HOME"] = str(root)
        env["INVOICE_SECRET_STORE"] = str(paths.secrets_dir(data) / "secrets.json")
        env.setdefault("PYTHONIOENCODING", "utf-8")

        print("[准备] 检查运行库（migrate，幂等）")
        code, output = run_migrate(
            python=python,
            src=src,
            config=config,
            key=paths.config_dir(data) / KEY_NAME,
            env=env,
        )
        if code != 0:
            if output:
                print(output)
            raise StartupError(
                f"运行库初始化没通过（migrate 退出码 {code}）",
                "先双击 bin\\doctor.cmd 看 [X] 项；配置坏了就重新运行配置向导。日志在 data\\logs。",
            )

        # 看板只有在窗口模式之外才自己开浏览器：否则会和窗口抢焦点
        services = build_services(
            python=python, data=data, port=port, open_browser=(ui == UI_BROWSER)
        )
        print("")
        print("AI 自动开票系统 正在运行")
        print(f"  看板：{desktop.console_url(port)}（口令见看板窗口或 data\\console-token.txt）")
        print("  关闭这个窗口 = 停止系统；日志在 data\\logs")
        print("")
        for service in services:
            start(service, env=env, log_dir=log_dir, cwd=src, open_browser=(ui == UI_BROWSER))
        if once:
            time.sleep(3)
            return EXIT_OK

        url = desktop.console_url(port)
        if ui == UI_WINDOW:
            if not desktop.wait_until_ready(url):
                log("[!] 看板 30 秒内没有应答，仍尝试打开窗口；起不来请看 data\\logs 下的 console 日志")
            # 窗口出来之后控制台就没用了：按开关收起，出问题再从任务栏翻出来
            desktop.apply_console_mode(console_mode)
            result = desktop.run_window(url, log=log, task=guardian)
            if result.kind == desktop.BACKEND_WEBVIEW:
                print("[退出] 窗口已关闭，正在停止…")
                return int(exits["code"])
            log(f"[窗口] 已回退到默认浏览器（{result.reason}），本窗口继续在后台守护；Ctrl+C 停止")
            thread = threading.Thread(target=guardian, name="launcher-guardian", daemon=True)
            thread.start()
        else:
            thread = threading.Thread(target=guardian, name="launcher-guardian", daemon=True)
            thread.start()

        try:
            while thread.is_alive() and not stopping.is_set():
                stopping.wait(1)
        except KeyboardInterrupt:
            print("\n正在停止…")
        return int(exits["code"])
    except StartupError as exc:
        print("")
        print(f"[X] 启动失败：{exc.message}")
        print(f"  怎么办：{exc.fix}")
        return exc.exit_code
    except KeyboardInterrupt:
        print("\n正在停止…")
        return EXIT_OK
    finally:
        stopping.set()
        for service in services:
            stop(service)
        for service in services:
            if service.sink is not None:
                service.sink.close()
        launcher_sink.close()
        lock.release()
        print("已停止。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.deploy.launcher", description="AI 自动开票系统 · 启动器")
    parser.add_argument("--root", help="安装根目录（默认 %%LOCALAPPDATA%%\\AIInvoice）")
    parser.add_argument("--data-dir", help="数据目录（默认取 install-state.json）")
    parser.add_argument("--no-open-browser", action="store_true", help="启动时不打开看板（纯后台）")
    parser.add_argument(
        "--window",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="用原生窗口打开看板（默认；WebView2 不可用时回退默认浏览器）；--no-window 改用浏览器",
    )
    parser.add_argument(
        "--console",
        choices=desktop.CONSOLE_MODES,
        default=desktop.CONSOLE_MINIMIZE,
        help="窗口打开后怎么处理启动器的控制台（默认 minimize；排障用 keep）",
    )
    parser.add_argument("--once", action="store_true", help="只拉起不守护（排障用）")
    args = parser.parse_args(argv)
    return run(
        root=Path(args.root) if args.root else None,
        data_override=Path(args.data_dir) if args.data_dir else None,
        open_browser=not args.no_open_browser,
        window=args.window,
        console_mode=args.console,
        once=args.once,
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
