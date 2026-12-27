"""看板启动辅助：口令落盘、旧进程判定、自动打开浏览器。

Windows 用户双击 ``.cmd`` 后常把终端当成编辑器：按 ``Ctrl+C`` 想复制口令，
其实给进程发了中断信号，看板随之退出，浏览器再请求就是 ``Failed to fetch``。
所以口令除了打印到 stdout，还原子写入固定文件（默认 ``var/console-token.txt``），
用户可以从文件复制；同时记录看板进程 PID，下次启动能识别"旧文件对应进程已不在"。

安全约定：

- 口令文件与 PID 副文件都用 ``0600`` 创建并覆盖写（POSIX）；
  Windows 上 ``os.chmod`` 不能改 ACL，故额外调用 ``icacls`` 只授权当前用户（尽力而为，失败不阻断启动）；
- 口令本身仍是一次性、只在本进程本次启动内有效；文件只是方便复制，不是长期凭据。
"""

from __future__ import annotations

import getpass
import os
import subprocess
import tempfile
import webbrowser
from pathlib import Path

DEFAULT_TOKEN_FILE = Path("var") / "console-token.txt"
DEFAULT_PID_FILE_SUFFIX = ".pid"


def pid_path_for(token_file: Path | str) -> Path:
    """口令文件对应的 PID 副文件：``console-token.txt`` → ``console-token.pid``。"""
    return Path(token_file).with_suffix(DEFAULT_PID_FILE_SUFFIX)


def read_token_file(path: Path | str) -> str | None:
    """读回口令；文件不存在、不可读或为空一律返回 ``None``。"""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def read_pid_file(path: Path | str) -> int | None:
    """读 PID 副文件；格式不合法按"没有记录"处理。"""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
        pid = int(text)
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


def process_alive(pid: int | None) -> bool:
    """判断 PID 是否仍存活；``None`` / 非法值视为不存活。

    Windows 上不能用 ``os.kill(pid, 0)``：Python 会把它解释成 TerminateProcess，
    真的把进程杀掉。这里改用 ``OpenProcess`` + ``GetExitCodeProcess`` 只查询。
    """
    if pid is None or pid <= 0:
        return False
    if os.name == "nt":
        return _windows_process_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _windows_process_alive(pid: int) -> bool:  # pragma: no cover - 仅在 Windows 执行
    import ctypes
    from ctypes import wintypes

    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def token_is_stale(path: Path | str) -> bool:
    """口令文件存在、但写它的看板进程已不在 → 旧口令已作废，应覆盖并提示。"""
    token_file = Path(path)
    if read_token_file(token_file) is None:
        return False
    return not process_alive(read_pid_file(pid_path_for(token_file)))


def write_token_file(path: Path | str, token: str, *, pid: int) -> Path:
    """原子覆盖写口令与 PID 副文件，权限收紧到仅当前用户。"""
    target = Path(path)
    _atomic_write_private(target, token.strip() + "\n")
    _atomic_write_private(pid_path_for(target), f"{int(pid)}\n")
    return target


def _atomic_write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        _tighten_permissions(path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _tighten_permissions(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    if os.name == "nt":                       # pragma: no cover - 仅在 Windows 执行
        _restrict_windows_acl(path)


def _restrict_windows_acl(path: Path) -> None:  # pragma: no cover - 仅在 Windows 执行
    """尽力把 ACL 收紧到当前用户；失败（无 icacls、域账号解析失败）不阻断启动。"""
    user = getpass.getuser()
    if not user:
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            check=False,
            capture_output=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return


def open_dashboard(url: str) -> bool:
    """尝试用默认浏览器打开看板；任何失败只返回 ``False``，不影响服务。"""
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False
