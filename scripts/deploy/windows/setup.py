"""Windows 安装/修复/升级器（只依赖标准库，由安装包自带的嵌入式 Python 执行）。

为什么是脚本而不是 exe：安装器要做的事全是"复制 + 解包 + 校验 + 写指针"，
不需要编译；脚本能直接在交付流水线里被单测覆盖，出错时也有源码可查。

八个步骤（失败会停在那一步，并说清"发生了什么 / 怎么办"）：

1. 体检：Windows / 64 位 / 磁盘余量 / 是否已有安装
2. 校验安装包：按 ``manifest.json`` 逐个比对 sha256，坏包当场拒绝
3. 建目录：``versions\\<版本>``、``data`` 子目录、``bin``
4. 展开 Python 运行时并改写 ``python3xx._pth``（让嵌入式解释器能找到 site-packages 与源码）
5. 离线装依赖：直接把 wheel 解包进 ``site-packages``（不联网、不调用 pip、不需要编译器）
6. 展开程序文件，写 ``bin\\launch.cmd`` / ``setup-config.cmd`` / ``doctor.cmd`` 与 ``current.txt``
7. 创建桌面与开始菜单快捷方式（非 Windows 跳过，失败只告警不阻断）
8. 自检 ``app.deploy.doctor``

幂等：重复运行同一个安装包 = 修复。依赖指纹没变就跳过；**data 目录里的配置、凭据、
运行库、存档、日志一律不覆盖**。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any, Iterable

SETUP_VERSION = "1"
MANIFEST_SCHEMA = "AIInvoice/install-manifest/1"
MANIFEST_NAME = "manifest.json"
MIN_FREE_BYTES = 500 * 1024 * 1024
TOTAL_STEPS = 8

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_ENV = 3
EXIT_EXTERNAL = 4


class StepError(Exception):
    """安装失败：带步骤号与"怎么办"，由 ``main`` 统一打印。"""

    def __init__(self, step: int, title: str, message: str, fix: str, exit_code: int = EXIT_ENV) -> None:
        self.step = step
        self.title = title
        self.message = message
        self.fix = fix
        self.exit_code = exit_code
        super().__init__(message)


# ---------------------------------------------------------------------------
# 输出与日志
# ---------------------------------------------------------------------------


class Reporter:
    """同时写屏幕与 install.log；日志只记路径与结果，不记凭据。"""

    def __init__(self, log_path: Path | None = None) -> None:
        self.log_path = log_path
        self._log_file = None
        if log_path is not None:
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                self._log_file = log_path.open("a", encoding="utf-8", newline="\n")
            except OSError:
                self._log_file = None

    def line(self, text: str = "") -> None:
        print(text, flush=True)
        if self._log_file is not None:
            self._log_file.write(text + "\n")
            self._log_file.flush()

    def step(self, index: int, title: str) -> None:
        self.line(f"\n===== 第 {index}/{TOTAL_STEPS} 步：{title} =====")

    def ok(self, text: str) -> None:
        self.line(f"[OK] {text}")

    def warn(self, text: str) -> None:
        self.line(f"[!] {text}")

    def fail(self, text: str) -> None:
        self.line(f"[X] {text}")

    def close(self) -> None:
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None


# ---------------------------------------------------------------------------
# 纯函数（单测直接调这些，不需要 Windows）
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_manifest(payload: Path) -> dict[str, Any]:
    manifest_path = payload / MANIFEST_NAME
    if not manifest_path.is_file():
        raise StepError(
            2,
            "校验安装包",
            f"安装包里没有 {MANIFEST_NAME}：{payload}",
            "安装包不完整（拷贝过程被中断或解压工具丢了文件），请重新解压整个 zip 再运行 setup.cmd。",
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StepError(
            2, "校验安装包", f"{MANIFEST_NAME} 不是合法 JSON：{exc}", "重新解压安装包；仍失败请联系服务商。"
        ) from exc
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise StepError(
            2,
            "校验安装包",
            f"清单版本不认识：{manifest.get('schema')!r}",
            "安装器与安装包版本不匹配，请使用同一个 zip 里的 setup.py。",
        )
    if not isinstance(manifest.get("files"), dict):
        raise StepError(2, "校验安装包", "清单里没有 files 清单", "重新解压安装包；仍失败请联系服务商。")
    return manifest


def verify_payload(payload: Path, manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    """逐个比对 sha256；只报前 5 个差异，避免刷屏。"""
    data = manifest or load_manifest(payload)
    bad: list[str] = []
    missing: list[str] = []
    for relative, expected in sorted(data["files"].items()):
        target = payload / relative
        if not target.is_file():
            missing.append(relative)
            continue
        if sha256_file(target) != expected:
            bad.append(relative)
    if missing or bad:
        parts = []
        if missing:
            parts.append("缺文件：" + "、".join(missing[:5]) + ("…" if len(missing) > 5 else ""))
        if bad:
            parts.append("内容不一致：" + "、".join(bad[:5]) + ("…" if len(bad) > 5 else ""))
        raise StepError(
            2,
            "校验安装包",
            "安装包损坏或被杀毒软件改过（" + "；".join(parts) + "）",
            "重新解压/重新拷贝安装包；如果反复失败，把这条提示连同 install.log 发给服务商。",
        )
    return data


def pth_name(python_dir: Path) -> str:
    for item in sorted(python_dir.glob("python3*._pth")):
        return item.name
    raise StepError(
        4,
        "展开 Python 运行时",
        f"{python_dir} 里没有 python3xx._pth（不像官方嵌入式 Python 包）",
        "安装包里的 python 目录不完整，请重新下载安装包。",
    )


def pth_content(stdlib_zip: str) -> str:
    """嵌入式解释器的搜索路径；``import site`` 必须保留，否则 site-packages 不生效。"""
    return "\n".join(
        [
            stdlib_zip,
            ".",
            r"..\site-packages",
            r"..\src",
            "import site",
            "",
        ]
    )


def check_payload_python(payload: Path) -> Path:
    python_dir = payload / "python"
    if not (python_dir / "python.exe").is_file():
        raise StepError(
            4,
            "展开 Python 运行时",
            f"安装包里没有 {python_dir / 'python.exe'}",
            "安装包不完整，请重新解压整个 zip。",
        )
    return python_dir


def check_host(*, require_windows: bool = True) -> None:
    if require_windows and os.name != "nt":
        raise StepError(
            1,
            "环境检查",
            "这个安装程序只能在 Windows 上运行",
            "在 Windows 10/11 上运行 setup.cmd；服务器/开发机请用源码方式启动。",
        )
    bits = struct.calcsize("P") * 8
    if bits != 64:
        raise StepError(
            1,
            "环境检查",
            f"当前 Python 是 {bits} 位，依赖只有 64 位版本",
            "使用 64 位安装包（文件名带 x64 / amd64），不要用 32 位系统。",
        )


def check_disk(path: Path) -> int:
    anchor = path
    while not anchor.exists() and anchor != anchor.parent:
        anchor = anchor.parent
    try:
        free = shutil.disk_usage(anchor).free
    except OSError as exc:
        raise StepError(
            1, "环境检查", f"读不到磁盘余量（{anchor}）：{exc}", "确认安装目录所在磁盘可访问后重试。"
        ) from exc
    if free < MIN_FREE_BYTES:
        raise StepError(
            1,
            "环境检查",
            f"磁盘只剩 {free / 1024 / 1024:.0f}MB，至少要 500MB",
            "清理磁盘（清空回收站 / 删旧安装版本）后重试；也可以把安装目录换到空间更大的盘。",
        )
    return free


def ensure_layout(root: Path, version: str, data: Path) -> dict[str, Path]:
    layout = {
        "root": root,
        "version_dir": root / "versions" / version,
        "python_dir": root / "versions" / version / "python",
        "site_packages": root / "versions" / version / "site-packages",
        "src_dir": root / "versions" / version / "src",
        "bin_dir": root / "bin",
        "data": data,
    }
    try:
        for key in ("version_dir", "python_dir", "site_packages", "src_dir", "bin_dir", "data"):
            layout[key].mkdir(parents=True, exist_ok=True)
        for name in ("config", "secrets", "logs", "backups", "archive"):
            (data / name).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StepError(
            3,
            "创建目录",
            f"{exc}",
            "目录可能被别的程序占用（杀毒软件/同步盘），或当前用户没有写权限；换一个安装目录或用有权限的账户。",
        ) from exc
    return layout


def install_python(payload: Path, layout: dict[str, Path], manifest: dict[str, Any]) -> Path:
    source = check_payload_python(payload)
    target: Path = layout["python_dir"]
    try:
        shutil.copytree(source, target, dirs_exist_ok=True)
    except OSError as exc:
        raise StepError(
            4,
            "展开 Python 运行时",
            f"复制到 {target} 失败：{exc}",
            "先关掉所有本系统的窗口（可能占用 python.exe），再重试；仍失败请重启电脑。",
        ) from exc
    stdlib_zip = str(manifest.get("python", {}).get("stdlib_zip") or "python313.zip")
    pth = target / pth_name(target)
    pth.write_text(pth_content(stdlib_zip), encoding="utf-8")
    return target


def wheel_entries(archive: zipfile.ZipFile) -> Iterable[tuple[str, str]]:
    """把 wheel 里的文件映射成 site-packages 内的相对路径（处理 .data/purelib|platlib）。"""
    for info in archive.infolist():
        if info.is_dir():
            continue
        name = info.filename
        parts = name.split("/")
        if len(parts) > 2 and parts[0].endswith(".data"):
            kind = parts[1]
            if kind in ("purelib", "platlib"):
                yield "/".join(parts[2:]), name
            continue
        if name.endswith(".dist-info/RECORD") or name.endswith(".dist-info/INSTALLER"):
            continue
        yield name, name


def install_wheels(wheels_dir: Path, site_packages: Path, reporter: Reporter | None = None) -> dict[str, str]:
    """离线装依赖：解包 wheel，不调用 pip；指纹一致就跳过（幂等）。"""
    wheels = sorted(wheels_dir.glob("*.whl"))
    if not wheels:
        raise StepError(
            5,
            "安装依赖",
            f"{wheels_dir} 里没有 wheel 文件",
            "安装包不完整（wheels 目录被清空），请重新解压整个 zip。",
        )
    fingerprint = {wheel.name: sha256_file(wheel) for wheel in wheels}
    marker = site_packages / ".installed.json"
    if marker.is_file():
        try:
            previous = json.loads(marker.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            previous = {}
        if previous.get("wheels") == fingerprint:
            if reporter:
                reporter.ok(f"依赖已是最新（{len(wheels)} 个包），跳过解包")
            return fingerprint
    try:
        if site_packages.exists():
            shutil.rmtree(site_packages)
        site_packages.mkdir(parents=True, exist_ok=True)
        for wheel in wheels:
            with zipfile.ZipFile(wheel) as archive:
                for relative, member in wheel_entries(archive):
                    destination = site_packages / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, destination.open("wb") as output:
                        shutil.copyfileobj(source, output)
    except (OSError, zipfile.BadZipFile) as exc:
        raise StepError(
            5,
            "安装依赖",
            f"{exc}",
            "安装包可能被下载/拷贝损坏，或文件被杀毒软件锁住；重新解压安装包后重试。",
        ) from exc
    marker.write_text(
        json.dumps({"wheels": fingerprint, "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=2) + "\n",
        encoding="utf-8",
    )
    if reporter:
        reporter.ok(f"已解包 {len(wheels)} 个依赖包（离线，未联网）")
    return fingerprint


def install_src(payload: Path, layout: dict[str, Path], reporter: Reporter | None = None) -> None:
    source = payload / "src"
    if not (source / "app" / "__init__.py").is_file():
        raise StepError(
            6,
            "展开程序文件",
            f"安装包里没有程序源码：{source}",
            "安装包不完整，请重新解压整个 zip。",
        )
    target: Path = layout["src_dir"]
    try:
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target)
    except OSError as exc:
        raise StepError(
            6,
            "展开程序文件",
            f"复制到 {target} 失败：{exc}",
            "关掉所有本系统窗口后重试；仍失败请重启电脑（文件被占用）。",
        ) from exc
    if reporter:
        reporter.ok(f"程序文件已就位：{target}")


def current_version(root: Path) -> str | None:
    try:
        return (root / "current.txt").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def detect_mode(root: Path, version: str) -> str:
    current = current_version(root)
    if current is None:
        return "fresh"
    return "repair" if current == version else "upgrade"


def write_current(root: Path, version: str) -> None:
    (root / "current.txt").write_text(version + "\n", encoding="utf-8")


CMD_HEADER = r"""@echo off
chcp 65001 >nul
setlocal
set "ROOT=%~dp0.."
set /p VER=<"%ROOT%\current.txt"
set "AIINVOICE_HOME=%ROOT%"
set "INVOICE_SECRET_STORE=%ROOT%\data\secrets\secrets.json"
"""

DOCTOR_CMD = CMD_HEADER + r""""%ROOT%\versions\%VER%\python\python.exe" -m app.deploy.doctor --root "%ROOT%" %*
echo.
pause
"""

LAUNCH_CMD = CMD_HEADER + r""""%ROOT%\versions\%VER%\python\python.exe" -m app.deploy.launcher --root "%ROOT%" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo 系统没有正常启动（错误码 %RC%），上面的提示写了原因；日志在 %ROOT%\data\logs
  pause
)
exit /b %RC%
"""

SETUP_CONFIG_CMD = CMD_HEADER + r""""%ROOT%\versions\%VER%\python\python.exe" -m app.deploy.wizard --root "%ROOT%" %*
echo.
pause
"""

MAKE_SHORTCUT_PS = r"""param(
  [Parameter(Mandatory=$true)][string]$Target,
  [Parameter(Mandatory=$true)][string]$Name,
  [Parameter(Mandatory=$true)][string]$WorkDir,
  [string]$Desc = '',
  [ValidateSet('desktop','startmenu')][string]$Scope = 'desktop',
  [string]$Folder = ''
)
$ErrorActionPreference = 'Stop'
if ($Scope -eq 'desktop') {
  $dir = [Environment]::GetFolderPath('Desktop')
} else {
  $dir = Join-Path ([Environment]::GetFolderPath('Programs')) $Folder
}
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$dest = Join-Path $dir ($Name + '.lnk')
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($dest)
$shortcut.TargetPath = $Target
$shortcut.WorkingDirectory = $WorkDir
$shortcut.Description = $Desc
$shortcut.WindowStyle = 7
$shortcut.Save()
Write-Output $dest
"""


def write_bin_scripts(layout: dict[str, Path]) -> list[Path]:
    """bin 目录只放"指向当前版本"的小入口，升级换版本时不用重建快捷方式。"""
    written: list[Path] = []
    for name, content in (
        ("doctor.cmd", DOCTOR_CMD),
        ("launch.cmd", LAUNCH_CMD),
        ("setup-config.cmd", SETUP_CONFIG_CMD),
    ):
        target = layout["bin_dir"] / name
        target.write_text(content.replace("\n", "\r\n"), encoding="utf-8", newline="")
        written.append(target)
    (layout["bin_dir"] / "_make_shortcut.ps1").write_text(
        MAKE_SHORTCUT_PS.replace("\n", "\r\n"), encoding="utf-8", newline=""
    )
    return written


def powershell_exe() -> Path:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    return Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def make_shortcut(
    *,
    bin_dir: Path,
    work_dir: Path,
    target: Path,
    name: str,
    description: str,
    scope: str,
    folder: str = "",
) -> None:
    command = [
        str(powershell_exe()),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(bin_dir / "_make_shortcut.ps1"),
        "-Target",
        str(target),
        "-Name",
        name,
        "-WorkDir",
        str(work_dir),
        "-Desc",
        description,
        "-Scope",
        scope,
    ]
    if folder:
        command += ["-Folder", folder]
    result = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    if result.returncode != 0:
        raise OSError((result.stderr or result.stdout or "").strip() or "powershell 返回非零")


def create_shortcuts(layout: dict[str, Path], reporter: Reporter) -> None:
    """桌面 + 开始菜单快捷方式；非 Windows 一律跳过（联调/单测）。"""
    if os.name != "nt":
        reporter.warn("非 Windows 环境：跳过快捷方式创建（真机安装时会创建）")
        return
    bin_dir = layout["bin_dir"]
    work_dir = layout["root"]
    launch = bin_dir / "launch.cmd"
    common = {"bin_dir": bin_dir, "work_dir": work_dir}
    try:
        make_shortcut(
            **common,
            target=launch,
            name="AI 自动开票系统",
            description="AI 自动开票系统（关掉窗口即停止）",
            scope="desktop",
        )
        make_shortcut(
            **common,
            target=launch,
            name="启动",
            description="AI 自动开票系统",
            scope="startmenu",
            folder="AI 自动开票系统",
        )
        make_shortcut(
            **common,
            target=bin_dir / "setup-config.cmd",
            name="配置向导",
            description="填写企业 ID、机器人 Secret、模型 Key、柠檬云 Key",
            scope="startmenu",
            folder="AI 自动开票系统",
        )
        make_shortcut(
            **common,
            target=bin_dir / "doctor.cmd",
            name="自检",
            description="检查安装、配置、库与端口",
            scope="startmenu",
            folder="AI 自动开票系统",
        )
        reporter.ok("快捷方式已创建：桌面 +「开始菜单 → AI 自动开票系统」")
    except OSError as exc:
        reporter.warn(f"快捷方式没建成：{exc}")
        reporter.warn(r"不影响使用：右键 bin\launch.cmd → 发送到 → 桌面快捷方式")


def write_state(root: Path, data: Path, version: str) -> None:
    state_path = root / "install-state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = {}
    state.update(
        {
            "schema": "install-state/1",
            "data_dir": str(data),
            "last_version": version,
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    )
    state.setdefault("console_port", 8720)
    tmp = state_path.with_name(state_path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def run_doctor(
    layout: dict[str, Path],
    reporter: Reporter,
    *,
    require_config: bool = False,
) -> int:
    python = layout["python_dir"] / "python.exe"
    if not python.is_file():
        python = layout["python_dir"] / "python"
    command = [
        str(python),
        "-m",
        "app.deploy.doctor",
        "--root",
        str(layout["root"]),
        "--data-dir",
        str(layout["data"]),
    ]
    if require_config:
        command.append("--require-config")
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env["INVOICE_SECRET_STORE"] = str(layout["data"] / "secrets" / "secrets.json")
    try:
        result = subprocess.run(
            command,
            cwd=str(layout["src_dir"]),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reporter.warn(f"自检没能跑起来：{exc}")
        reporter.warn("这不影响文件已经装好；请手动运行 bin\\doctor.cmd 再看一次。")
        return EXIT_ENV
    output = (result.stdout or "").strip() or (result.stderr or "").strip()
    if output:
        reporter.line("")
        reporter.line(output)
    return result.returncode


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def default_target_root() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        local = Path(base) if base else Path.home() / "AppData" / "Local"
        return local / "AIInvoice"
    return Path.home() / ".aiinvoice"


def install(
    *,
    payload: Path,
    root: Path,
    data: Path,
    force: bool = False,
    skip_doctor: bool = False,
    require_config: bool = False,
    shortcuts: bool = True,
) -> int:
    reporter = Reporter(root / "install.log")
    try:
        reporter.line("AI 自动开票系统 · 安装程序")
        reporter.line(f"安装目录：{root}")
        reporter.line(f"数据目录：{data}")
        reporter.line(f"安装包：{payload}")

        reporter.step(1, "环境检查")
        check_host(require_windows=not force)
        free = check_disk(root)
        reporter.ok(f"系统检查通过（可用 {free / 1024 / 1024:.0f}MB）")

        reporter.step(2, "校验安装包")
        manifest = verify_payload(payload)
        reporter.ok(f"安装包完整（{len(manifest['files'])} 个文件，版本 {manifest.get('version')}）")

        version = str(manifest.get("version") or "").strip()
        if not version:
            raise StepError(2, "校验安装包", "清单里没有版本号", "请重新下载安装包。")
        previous = current_version(root)
        mode = detect_mode(root, version)
        if mode == "upgrade":
            reporter.line(f"模式：升级（{previous} → {version}）")
        elif mode == "repair":
            reporter.line(f"模式：同版本修复（{version}）")
        else:
            reporter.line(f"模式：首次安装（{version}）")

        reporter.step(3, "创建目录")
        layout = ensure_layout(root, version, data)
        reporter.ok(f"程序目录：{layout['version_dir']}")
        reporter.ok(f"数据目录：{layout['data']}（配置与凭据不会被安装器覆盖）")

        reporter.step(4, "展开 Python 运行时")
        python_dir = install_python(payload, layout, manifest)
        reporter.ok(f"Python 就位：{python_dir}（{manifest.get('python', {}).get('version', '未知版本')}）")

        reporter.step(5, "安装依赖")
        install_wheels(payload / "wheels", layout["site_packages"], reporter)

        reporter.step(6, "展开程序文件")
        install_src(payload, layout, reporter)
        entries = write_bin_scripts(layout)
        write_current(root, version)
        write_state(root, data, version)
        reporter.ok(f"启动入口已就位：{', '.join(item.name for item in entries)}")
        reporter.ok(f"当前版本指针已指向 {version}")

        reporter.step(7, "创建快捷方式")
        if shortcuts:
            create_shortcuts(layout, reporter)
        else:
            reporter.warn("已按参数跳过快捷方式（--no-shortcuts）")

        reporter.step(8, "自检")
        if skip_doctor:
            reporter.warn("已跳过自检（--skip-doctor）")
            return EXIT_OK

        code = run_doctor(layout, reporter, require_config=require_config)
        if code != EXIT_OK:
            reporter.fail("自检没通过：见上面的 [X] 项。文件已经装好，处理完再启动即可。")
            return code
        reporter.ok("自检通过")

        reporter.line("")
        reporter.line("安装完成。接下来：")
        config_path = data / "config" / "config.json"
        if not config_path.is_file():
            reporter.line("  1) 双击桌面「配置向导」（或 bin\\setup-config.cmd）填：")
            reporter.line("     企业 ID、机器人 Bot ID/Secret、模型 Key、柠檬云 Key、开票确认人")
            reporter.line("  2) 双击桌面「AI 自动开票系统」启动")
        else:
            reporter.line("  1) 双击桌面「AI 自动开票系统」启动")
            reporter.line("  2) 出问题先看 data\\logs，再把整个 logs 目录发给服务商")
        reporter.line(f"  安装日志：{root / 'install.log'}")
        return EXIT_OK
    except StepError as exc:
        reporter.line("")
        reporter.fail(f"第 {exc.step}/{TOTAL_STEPS} 步（{exc.title}）失败：{exc.message}")
        reporter.line(f"  怎么办：{exc.fix}")
        reporter.line(f"  安装日志：{root / 'install.log'}")
        return exc.exit_code
    except KeyboardInterrupt:
        reporter.fail("安装被中断；已装好的部分可以重跑同一个安装包修复。")
        return EXIT_ENV
    finally:
        reporter.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="setup.py", description="AI 自动开票系统 · Windows 安装程序")
    parser.add_argument("--payload", default="payload", help="payload 目录（默认脚本旁边的 payload）")
    parser.add_argument("--target-root", help="安装根目录（默认 %%LOCALAPPDATA%%\\AIInvoice）")
    parser.add_argument("--data-dir", help="数据目录（默认 <安装根>\\data）")
    parser.add_argument("--skip-doctor", action="store_true", help="跳过收尾自检（排障用）")
    parser.add_argument("--require-config", action="store_true", help="没有配置就算失败（无人值守安装用）")
    parser.add_argument("--no-shortcuts", action="store_true", help="不创建桌面/开始菜单快捷方式")
    parser.add_argument("--force", action="store_true", help="允许在非 Windows 上跑（仅开发自测）")
    args = parser.parse_args(argv)

    script_dir = Path(__file__).resolve().parent
    payload = Path(args.payload)
    if not payload.is_absolute():
        payload = (script_dir / payload).resolve()
    root = Path(args.target_root).expanduser() if args.target_root else default_target_root()
    data = Path(args.data_dir).expanduser() if args.data_dir else root / "data"
    return install(
        payload=payload,
        root=root,
        data=data,
        force=args.force,
        skip_doctor=args.skip_doctor,
        require_config=args.require_config,
        shortcuts=not args.no_shortcuts,
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
