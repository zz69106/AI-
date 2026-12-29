"""安装后自检：装完、升级后、启动前都能跑，输出人话 + 固定退出码。

设计约束（客户不是开发者）：

- 任何一项失败都要给"是什么 / 为什么 / 怎么办"，不打印 traceback；
- 不修改任何业务数据：只看、只读、最多尝试建目录与写探针文件；
- 退出码固定，安装器与启动器按码给不同提示：
  ``0`` 通过（可有警告）、``2`` 配置问题、``3`` 环境问题（依赖/目录/磁盘/端口）、
  ``4`` 外部依赖不可用（柠檬云 CLI 等）；
- ``--json`` 给诊断包与支持人员用，字段里**不含任何凭据明文**。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import struct
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from app.deploy import desktop, paths

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_ENV = 3
EXIT_EXTERNAL = 4

PASS = "pass"
WARN = "warn"
FAIL = "fail"

MIN_FREE_BYTES = 500 * 1024 * 1024


@dataclass
class Check:
    key: str
    title: str
    status: str
    detail: str
    fix: str = ""
    exit_code: int = EXIT_ENV
    extra: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 单项检查
# ---------------------------------------------------------------------------


def check_python() -> Check:
    version = ".".join(str(part) for part in sys.version_info[:3])
    bits = struct.calcsize("P") * 8
    extra = {"version": version, "bits": bits, "executable": sys.executable}
    if sys.version_info < (3, 11):
        return Check(
            "python",
            "Python 运行时",
            FAIL,
            f"{version}（{bits} 位）版本过低（需要 3.11 及以上）",
            "重新运行安装包；安装包自带 Python，不需要自己安装。",
            EXIT_ENV,
            extra,
        )
    if bits != 64:
        return Check(
            "python",
            "Python 运行时",
            FAIL,
            f"{version}（{bits} 位）是 32 位，装不下依赖（cryptography 只提供 64 位包）",
            "重新下载 64 位安装包（文件名带 x64 / amd64）。",
            EXIT_ENV,
            extra,
        )
    return Check("python", "Python 运行时", PASS, f"{version}（{bits} 位）", "", EXIT_OK, extra)


def check_deps(required: Iterable[str] = ("jsonschema", "cryptography", "aibot")) -> Check:
    import importlib.util

    missing = [name for name in required if importlib.util.find_spec(name) is None]
    if missing:
        return Check(
            "deps",
            "运行依赖",
            FAIL,
            "缺少：" + "、".join(missing),
            "安装包不完整：重新运行 setup.cmd（会补齐依赖，不动数据）；仍失败请把日志发给服务商。",
            EXIT_ENV,
            {"missing": missing},
        )
    return Check("deps", "运行依赖", PASS, "jsonschema / cryptography / 企微 SDK 都在", "", EXIT_OK)


def check_desktop(
    *,
    windows: bool | None = None,
    runtime: str | None = None,
    module_available: bool | None = None,
) -> Check:
    """桌面窗口能不能用；用不了也只是回退浏览器，所以永远不判失败。"""
    backend = desktop.detect_backend(
        window_requested=True,
        windows=windows,
        runtime=runtime,
        module_available=module_available,
    )
    extra = {"backend": backend.kind, "webview2": backend.version}
    if backend.kind == desktop.BACKEND_WEBVIEW:
        return Check("desktop", "桌面窗口", PASS, backend.reason, "", EXIT_OK, extra)
    return Check(
        "desktop",
        "桌面窗口",
        WARN,
        f"回退默认浏览器：{backend.reason}",
        "不影响使用：启动时会用默认浏览器打开看板。想要原生窗口，"
        "就装一次 WebView2 运行时（Windows 11 自带，Win10 随 Edge 更新）后重跑安装包。",
        EXIT_ENV,
        extra,
    )


def check_layout(root: str | Path, version: str | None = None) -> Check:
    root = Path(root)
    active = version or paths.read_current(root)
    if not active:
        return Check(
            "layout",
            "安装目录",
            FAIL,
            f"{root} 下没有 current.txt（不像装好的目录）",
            "重新运行安装包；若是源码目录，请用安装包安装后再自检。",
            EXIT_ENV,
            {"root": str(root)},
        )
    src = paths.src_dir(root, active)
    site = paths.site_packages_dir(root, active)
    missing = [str(item) for item in (src, site) if not item.is_dir()]
    if missing:
        return Check(
            "layout",
            "安装目录",
            FAIL,
            f"版本 {active} 缺目录：" + "、".join(missing),
            "重新运行安装包（同版本会修复缺失文件，不动数据）。",
            EXIT_ENV,
            {"root": str(root), "version": active},
        )
    return Check(
        "layout",
        "安装目录",
        PASS,
        f"{root}（当前版本 {active}）",
        "",
        EXIT_OK,
        {"root": str(root), "version": active, "versions": paths.installed_versions(root)},
    )


def check_writable(data: Path) -> Check:
    probes: list[str] = []
    try:
        for directory in (data, paths.config_dir(data), paths.logs_dir(data), paths.secrets_dir(data)):
            directory.mkdir(parents=True, exist_ok=True)
            probe = directory / ".write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            probes.append(str(directory))
    except OSError as exc:
        return Check(
            "writable",
            "数据目录可写",
            FAIL,
            f"{data} 写不进去：{exc}",
            "换一个数据目录（向导里可改），或把该目录从杀毒软件/同步盘的占用里排除后重试。",
            EXIT_ENV,
            {"data_dir": str(data)},
        )
    return Check("writable", "数据目录可写", PASS, str(data), "", EXIT_OK, {"data_dir": str(data)})


def check_disk(data: Path) -> Check:
    anchor = data
    while not anchor.exists() and anchor != anchor.parent:
        anchor = anchor.parent
    try:
        usage = shutil.disk_usage(anchor)
    except OSError as exc:
        return Check(
            "disk",
            "磁盘空间",
            WARN,
            f"读不到磁盘余量：{exc}",
            "确认数据目录所在磁盘可访问。",
            EXIT_ENV,
        )
    free_pct = usage.free / usage.total * 100 if usage.total else 0.0
    extra = {"free_bytes": usage.free, "total_bytes": usage.total, "free_pct": round(free_pct, 2)}
    if usage.free < MIN_FREE_BYTES:
        return Check(
            "disk",
            "磁盘空间",
            FAIL,
            f"只剩 {usage.free / 1024 / 1024:.0f}MB（至少要 500MB）",
            "清理磁盘或把数据目录换到空间更大的盘（向导里可改）。",
            EXIT_ENV,
            extra,
        )
    if free_pct < 10:
        return Check(
            "disk",
            "磁盘空间",
            WARN,
            f"只剩 {free_pct:.1f}%（低于 10% 会阻断开票）",
            "尽快清理；发票存档会持续占空间。",
            EXIT_ENV,
            extra,
        )
    return Check("disk", "磁盘空间", PASS, f"可用 {usage.free / 1024 / 1024:.0f}MB（{free_pct:.0f}%）", "", EXIT_OK, extra)


def check_config(
    config_path: Path,
    key_file: Path | None,
    store_path: Path,
    *,
    require: bool = False,
) -> tuple[Check, Any]:
    """返回（检查项, LoadedConfig|None）。配置不存在时是警告，``require`` 时是失败。"""
    if not config_path.is_file():
        status = FAIL if require else WARN
        return (
            Check(
                "config",
                "配置文件",
                status,
                f"还没有配置：{config_path}",
                "运行配置向导（安装目录 bin\\setup-config.cmd）填企业 ID、机器人 Secret、模型 Key、柠檬云 Key。",
                EXIT_CONFIG,
                {"path": str(config_path)},
            ),
            None,
        )
    try:
        from app.config.loader import load_config
        from app.config.secrets import DpapiSecretProvider
        from app.security.secret_store import SecretStore

        provider = DpapiSecretProvider(SecretStore(store_path))
        loaded = load_config(config_path, key_file=key_file, provider=provider)
    except Exception as exc:  # noqa: BLE001 - 自检必须把任何失败翻成人话
        code = getattr(exc, "code", "")
        message = getattr(exc, "message", str(exc))
        return (
            Check(
                "config",
                "配置文件",
                FAIL,
                f"读不出来：{message}",
                "配置被改过、或签名/密钥不匹配。重新运行配置向导生成一份，别手工改 config.json。",
                EXIT_CONFIG,
                {"path": str(config_path), "error_code": code},
            ),
            None,
        )
    return (
        Check(
            "config",
            "配置文件",
            PASS,
            f"验签与字段校验通过（{config_path}）",
            "",
            EXIT_OK,
            {
                "path": str(config_path),
                "tenant_id": loaded.settings.tenant_id,
                "corpid": loaded.settings.corpid,
                "agent_id": loaded.settings.agent_id,
                "lemon_mode": loaded.settings.lemon_mode,
            },
        ),
        loaded,
    )


def check_database(loaded: Any) -> Check:
    db_path = Path(loaded.settings.runtime_db_path)
    if not db_path.is_file():
        return Check(
            "database",
            "本地运行库",
            WARN,
            f"还没初始化：{db_path}",
            "第一次启动时会自动建库；如果启动后仍没有，说明启动失败，请查看 logs 目录。",
            EXIT_ENV,
            {"path": str(db_path)},
        )
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            result = connection.execute("PRAGMA quick_check").fetchone()
            tables = connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return Check(
            "database",
            "本地运行库",
            FAIL,
            f"打不开：{exc}",
            "库文件损坏或被别的进程占用。先退出所有本系统窗口；仍失败请从 backups 目录恢复。",
            EXIT_ENV,
            {"path": str(db_path)},
        )
    if not result or str(result[0]).lower() != "ok":
        return Check(
            "database",
            "本地运行库",
            FAIL,
            f"完整性检查未通过：{result[0] if result else '无返回'}",
            "停止开票，从 data\\backups 恢复最近一次备份，并把日志发给服务商。",
            EXIT_ENV,
            {"path": str(db_path)},
        )
    return Check(
        "database",
        "本地运行库",
        PASS,
        f"{db_path}（{tables} 张表，完整性 OK）",
        "",
        EXIT_OK,
        {"path": str(db_path), "tables": tables},
    )


def check_secrets(loaded: Any, store_path: Path) -> Check:
    try:
        from app.security.secret_store import SecretStore

        store = SecretStore(store_path)
    except Exception as exc:  # noqa: BLE001
        return Check(
            "secrets",
            "本机凭据库",
            FAIL,
            f"初始化失败：{exc}",
            "重新运行配置向导。",
            EXIT_CONFIG,
            {"path": str(store_path)},
        )
    settings = loaded.settings
    wanted = [settings.wecom_secret_ref, settings.model_api_key_ref]
    if settings.lemon_mode == "real":
        wanted.append(settings.lemon_api_key_ref)
    if settings.backup_enabled:
        wanted.append(settings.backup_key_ref)
    refs = set(store.refs())
    missing: list[str] = [ref for ref in wanted if ref not in refs]
    broken: list[str] = []
    for ref in [item for item in wanted if item in refs]:
        try:
            store.get(ref)
        except Exception:  # noqa: BLE001 - 解不开就是解不开，原因在 fix 里说
            broken.append(ref)
    extra = {"path": str(store_path), "refs": sorted(refs)}
    if missing or broken:
        detail = []
        if missing:
            detail.append("没填：" + "、".join(missing))
        if broken:
            detail.append("解不开：" + "、".join(broken))
        return Check(
            "secrets",
            "本机凭据库",
            FAIL,
            "；".join(detail),
            "运行配置向导补填对应项；如果是换过 Windows 用户或换过机器，需要重新填一遍（密文绑定当前用户）。",
            EXIT_CONFIG,
            extra,
        )
    return Check("secrets", "本机凭据库", PASS, f"{len(wanted)} 个引用都能解开", "", EXIT_OK, extra)


def check_port(port: int) -> Check:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return Check(
                "port",
                "看板端口",
                WARN,
                f"127.0.0.1:{port} 被占用",
                "启动器会自动改用下一个空闲端口并在窗口里提示；也可以关掉占用该端口的程序。",
                EXIT_ENV,
                {"port": port},
            )
    return Check("port", "看板端口", PASS, f"127.0.0.1:{port} 可用", "", EXIT_OK, {"port": port})


def check_lemon(loaded: Any) -> Check:
    settings = loaded.settings
    if settings.lemon_mode != "real":
        return Check(
            "lemon",
            "柠檬云 CLI",
            PASS,
            "当前是 stub 模式（不调用柠檬云）",
            "",
            EXIT_OK,
            {"mode": settings.lemon_mode},
        )
    launcher = Path(settings.lemon_launcher_path) if settings.lemon_launcher_path else None
    runtime = Path(settings.lemon_runtime_dir) if settings.lemon_runtime_dir else None
    problems = []
    if launcher is None or not launcher.is_file():
        problems.append(f"launcher 不存在：{launcher or '未配置'}")
    if runtime is None or not runtime.is_dir():
        problems.append(f"runtime 目录不存在：{runtime or '未配置'}")
    if problems:
        return Check(
            "lemon",
            "柠檬云 CLI",
            FAIL,
            "；".join(problems),
            "在配置向导里重新选择 skill-launcher.exe 的完整路径（柠檬云 CLI 不随安装包分发）。",
            EXIT_EXTERNAL,
            {"launcher": str(launcher) if launcher else "", "runtime": str(runtime) if runtime else ""},
        )
    return Check("lemon", "柠檬云 CLI", PASS, str(launcher), "", EXIT_OK, {"launcher": str(launcher)})


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------


def store_file(data: str | Path) -> Path:
    """凭据库位置：环境变量优先（启动器会用同一个变量指向自定义数据目录）。"""
    override = os.environ.get("INVOICE_SECRET_STORE", "").strip()
    if override:
        return Path(override).expanduser()
    return paths.secrets_dir(data) / "secrets.json"


def run(
    *,
    root: str | Path | None = None,
    data_override: str | Path | None = None,
    config_path: str | Path | None = None,
    key_file: str | Path | None = None,
    port: int | None = None,
    require_config: bool = False,
    require_install_layout: bool = True,
) -> list[Check]:
    root_path = Path(root) if root else paths.default_install_root()
    data = paths.data_dir(root_path, data_override)
    config = Path(config_path) if config_path else paths.config_dir(data) / "config.json"
    key = Path(key_file) if key_file else paths.config_dir(data) / "config.key"
    store_path = store_file(data)
    checks: list[Check] = [check_python(), check_deps(), check_desktop()]
    if require_install_layout:
        checks.append(check_layout(root_path))
    checks.extend([check_writable(data), check_disk(data)])
    config_check, loaded = check_config(
        config, key if key.is_file() else None, store_path, require=require_config
    )
    checks.append(config_check)
    if loaded is not None:
        checks.append(check_database(loaded))
        checks.append(check_secrets(loaded, store_path))
        checks.append(check_lemon(loaded))
    checks.append(check_port(port if port is not None else paths.console_port(root_path)))
    return checks


def exit_code_of(checks: list[Check]) -> int:
    for code in (EXIT_CONFIG, EXIT_ENV, EXIT_EXTERNAL):
        if any(item.status == FAIL and item.exit_code == code for item in checks):
            return code
    return EXIT_OK


def render(checks: list[Check], *, root: str | Path | None = None, data: str | Path | None = None) -> str:
    # 不用 ✓/✗：控制台被重定向到文件时（cp936）会 UnicodeEncodeError
    marks = {PASS: "OK", WARN: "!", FAIL: "X"}
    lines = ["AI 自动开票系统 · 自检", ""]
    if root:
        lines.append(f"安装根：{root}")
    if data:
        lines.append(f"数据目录：{data}")
    lines.append("")
    for item in checks:
        lines.append(f"[{marks.get(item.status, '?')}] {item.title}：{item.detail}")
        if item.fix and item.status != PASS:
            lines.append(f"    怎么办：{item.fix}")
    passed = sum(1 for item in checks if item.status == PASS)
    warned = sum(1 for item in checks if item.status == WARN)
    failed = sum(1 for item in checks if item.status == FAIL)
    lines.append("")
    lines.append(f"共 {len(checks)} 项：{passed} 通过，{warned} 警告，{failed} 失败")
    if failed:
        lines.append("结论：有必须先处理的问题（见上面标 [X] 的行）；处理完再启动。")
    elif warned:
        lines.append("结论：可以启动，但建议处理标 ! 的项。")
    else:
        lines.append("结论：全部通过。")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.deploy.doctor", description="安装后自检（人话输出）")
    parser.add_argument("--root", help="安装根目录（默认 %%LOCALAPPDATA%%\\AIInvoice）")
    parser.add_argument("--data-dir", help="数据目录（默认取 install-state.json 或 <安装根>\\data）")
    parser.add_argument("--config", help="配置文件路径")
    parser.add_argument("--key-file", help="配置签名密钥路径")
    parser.add_argument("--port", type=int, help="看板端口（默认取 install-state.json 或 8720）")
    parser.add_argument("--require-config", action="store_true", help="没有配置就算失败（安装器收尾用）")
    parser.add_argument("--no-layout", action="store_true", help="跳过安装目录检查（源码目录里调试用）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（给诊断包/支持人员）")
    args = parser.parse_args(argv)

    root = Path(args.root) if args.root else paths.default_install_root()
    data = paths.data_dir(root, args.data_dir)
    checks = run(
        root=root,
        data_override=args.data_dir,
        config_path=args.config,
        key_file=args.key_file,
        port=args.port,
        require_config=args.require_config,
        require_install_layout=not args.no_layout,
    )
    if args.json:
        print(
            json.dumps(
                {
                    "ok": exit_code_of(checks) == EXIT_OK,
                    "exit_code": exit_code_of(checks),
                    "root": str(root),
                    "data_dir": str(data),
                    "checks": [asdict(item) for item in checks],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(render(checks, root=root, data=data))
    return exit_code_of(checks)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
