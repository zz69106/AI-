r"""安装目录规范（唯一口径：安装器、启动器、自检、卸载都从这里取路径）。

```
<安装根>\                       默认 %LOCALAPPDATA%\AIInvoice（可用 AIINVOICE_HOME 覆盖）
├─ versions\<版本>\             python\ + site-packages\ + src\
├─ current.txt                  当前版本号，回滚就是改这一行
├─ install-state.json           数据目录、看板端口、上次启动结果
├─ bin\                         快捷方式指向这里
└─ data\                        配置 / 凭据 / 库 / 存档 / 日志 / 备份（升级与卸载都不删）
```

约定：**程序目录可以整个删掉重装，数据目录不能丢**。所以路径全部由本模块推导，
不在各脚本里各写一遍。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

APP_NAME = "AIInvoice"
ENV_HOME = "AIINVOICE_HOME"
STATE_SCHEMA = "install-state/1"
DEFAULT_PORT = 8720


def default_install_root() -> Path:
    """仅当前用户：不写系统目录，不触发 UAC。"""
    override = os.environ.get(ENV_HOME, "").strip()
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        local = Path(base) if base else Path.home() / "AppData" / "Local"
        return local / APP_NAME
    return Path.home() / ".aiinvoice"


def version_dir(root: str | Path, version: str) -> Path:
    return Path(root) / "versions" / str(version)


def src_dir(root: str | Path, version: str) -> Path:
    return version_dir(root, version) / "src"


def site_packages_dir(root: str | Path, version: str) -> Path:
    return version_dir(root, version) / "site-packages"


def python_dir(root: str | Path, version: str) -> Path:
    return version_dir(root, version) / "python"


def current_file(root: str | Path) -> Path:
    return Path(root) / "current.txt"


def read_current(root: str | Path) -> str | None:
    path = current_file(root)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def write_current(root: str | Path, version: str) -> Path:
    path = current_file(root)
    atomic_write_text(path, str(version).strip() + "\n")
    return path


def installed_versions(root: str | Path) -> list[str]:
    directory = Path(root) / "versions"
    if not directory.is_dir():
        return []
    return sorted((item.name for item in directory.iterdir() if item.is_dir()))


def previous_version(root: str | Path) -> str | None:
    """回滚目标：排除当前版本后，按版本号倒序取第一个（安装器按语义版本命名目录）。"""
    current = read_current(root)
    candidates = [item for item in installed_versions(root) if item != current]
    return candidates[-1] if candidates else None


def state_file(root: str | Path) -> Path:
    return Path(root) / "install-state.json"


def read_state(root: str | Path) -> dict[str, Any]:
    try:
        document = json.loads(state_file(root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return document if isinstance(document, dict) else {}


def write_state(root: str | Path, patch: dict[str, Any]) -> dict[str, Any]:
    """合并写入（不整份覆盖），断电最多丢最后一次补丁。"""
    document = read_state(root)
    document.update(patch)
    document["schema"] = STATE_SCHEMA
    atomic_write_text(state_file(root), json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    return document


def data_dir(root: str | Path, override: str | Path | None = None) -> Path:
    """数据目录：显式参数 > install-state.json 记录 > ``<安装根>\\data``。"""
    if override:
        return Path(override).expanduser()
    recorded = str(read_state(root).get("data_dir") or "").strip()
    if recorded:
        return Path(recorded)
    return Path(root) / "data"


def config_dir(data: str | Path) -> Path:
    return Path(data) / "config"


def logs_dir(data: str | Path) -> Path:
    return Path(data) / "logs"


def archive_dir(data: str | Path) -> Path:
    return Path(data) / "archive"


def backups_dir(data: str | Path) -> Path:
    return Path(data) / "backups"


def secrets_dir(data: str | Path) -> Path:
    return Path(data) / "secrets"


def console_port(root: str | Path) -> int:
    try:
        return int(read_state(root).get("console_port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        return DEFAULT_PORT


def atomic_write_text(path: str | Path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    tmp = Path(raw_tmp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return target
