"""组装 Windows 离线安装包（可在 Linux/macOS 上跑，不需要 Windows 构建机）。

产出：``dist/AIInvoice-Setup-<版本>.zip``

```
setup.cmd / setup.py            客户端双击入口与安装逻辑
README-先读我.txt                三句话说明
payload/python/                 官方嵌入式 Python（解包后由安装器改写 _pth）
payload/wheels/                 全部 win_amd64 / py3-none-any wheel（离线装依赖，零编译）
payload/src/                    app/ + contracts/ + config/ + docs/
payload/manifest.json           逐文件 sha256 + 版本 + Python 版本
```

依赖侧有两个"坑"，在本脚本里就地处理掉（见 ``SDIST_ONLY_PACKAGES`` /
``WINDOWS_ONLY_PACKAGES``）：

- ``proxy-tools``（pywebview 的传递依赖）只发 sdist：构建机上打成 wheel，客户机仍只解包 wheel；
- ``pythonnet`` 带 ``sys_platform == "win32"`` 标记，在 Linux 构建机上会被跳过：
  按目标平台显式补拉，并在 ``verify_wheels`` 里检查 ``Python.Runtime.dll`` 真的在 wheel 里。

为什么不用 PyInstaller：跨平台打不出 Windows exe；嵌入式 Python 方案能在本流水线里
组装、校验、单测，唯一需要真机的只有"双击安装"这一步（见 docs/S10 的验收清单）。

常用命令：

```
# 正常构建（需要联网拉 Python 与 wheel，产物可复现地打 zip）
python scripts/deploy/build_bundle.py --version 1.0.0

# 完全离线构建（已有 python zip 与 wheels 目录时）
python scripts/deploy/build_bundle.py --version 1.0.0 \
  --python-zip /path/python-3.13.7-embed-amd64.zip --wheels-dir /path/wheels
```
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = Path(__file__).resolve().parent
WINDOWS_DIR = DEPLOY_DIR / "windows"
PINS_DIR = DEPLOY_DIR / "pins"

MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA = "AIInvoice/install-manifest/1"
DEFAULT_PYTHON_VERSION = "3.13.7"
RUNTIME_REQUIREMENTS = "requirements-runtime.txt"
PLATFORM_TAG = "win_amd64"
PYTHON_TAG = "313"

SRC_ROOTS = ("app", "contracts", "config", "docs")
SRC_FILES = ("README.md", RUNTIME_REQUIREMENTS)
EXCLUDE_DIRS = {"__pycache__", ".pytest_cache", ".git", "var", "dist", "tests"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".key", ".sig"}

#: 只发 sdist 的纯 Python 包（pywebview 的传递依赖）：在构建机上打成 wheel，
#: 客户机仍然只解包 wheel，不需要 pip、不需要编译器。
SDIST_ONLY_PACKAGES = ("proxy-tools",)
#: 带 ``sys_platform == "win32"`` 标记的依赖在 Linux 构建机上会被过滤掉，
#: 必须按目标平台显式再拉一遍，否则装到客户机上 ``import webview`` 直接失败。
WINDOWS_ONLY_PACKAGES = ("pythonnet",)
#: 装完必须存在的发行包；缺一个就当场终止构建，别把坏包发给客户。
REQUIRED_WHEEL_DISTS = ("pywebview", "pythonnet", "clr_loader", "bottle", "proxy_tools")
#: 必须真的躺在 wheel 里的本机 DLL（pywebview 靠它们找 WebView2 运行时）
REQUIRED_WHEEL_FILES = (
    ("pywebview", "runtimes/win-x64/native/WebView2Loader.dll"),
    ("pywebview", "Microsoft.Web.WebView2.Core.dll"),
    ("pythonnet", "Python.Runtime.dll"),
)

README_TXT = """AI 自动开票系统 · 安装说明
================================

1. 把这个 zip 整个解压到一个本地文件夹（不要放在压缩包里直接双击，
   也不要放在 OneDrive / 网盘同步目录里）。
2. 双击 setup.cmd，等它跑完。不需要预装 Python，也不需要联网。
3. 装完运行 bin\\setup-config.cmd 完成首次配置，
   然后双击桌面快捷方式启动。
4. 启动后会打开一个没有地址栏的窗口，那就是看板；关掉窗口就是退出系统。
   窗口打不开时会自动用默认浏览器打开，功能一样。
5. 装到哪里：%LOCALAPPDATA%\\AIInvoice
   数据（配置、凭据、发票存档、日志）在 data 子目录，卸载不会删除。
6. 出问题：把 data\\logs 整个目录和安装目录下的 install.log 一起发给服务商。
"""


class BuildError(Exception):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def human(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{size}B"
        size /= 1024
    return f"{size:.1f}GB"


# ---------------------------------------------------------------------------
# 取料：嵌入式 Python + wheel
# ---------------------------------------------------------------------------


def python_zip_name(version: str) -> str:
    return f"python-{version}-embed-amd64.zip"


def python_zip_url(version: str) -> str:
    return f"https://www.python.org/ftp/python/{version}/{python_zip_name(version)}"


def ensure_python_zip(version: str, cache_dir: Path, *, provided: Path | None = None) -> Path:
    if provided is not None:
        if not provided.is_file():
            raise BuildError(f"--python-zip 指向的文件不存在：{provided}")
        return provided
    target = cache_dir / python_zip_name(version)
    if not target.is_file():
        cache_dir.mkdir(parents=True, exist_ok=True)
        print(f"下载嵌入式 Python：{python_zip_url(version)}")
        try:
            with urllib.request.urlopen(python_zip_url(version), timeout=120) as response:
                data = response.read()
        except OSError as exc:
            raise BuildError(
                f"下载 {python_zip_name(version)} 失败：{exc}\n"
                "  离线环境请用 --python-zip 指定本地文件。"
            ) from exc
        target.write_bytes(data)
    verify_pin(target, PINS_DIR / f"{python_zip_name(version)}.sha256")
    return target


def verify_pin(archive: Path, pin_file: Path) -> None:
    """有 pin 就严格比对；没有 pin 只记录（首次构建可用 --write-pin 生成）。"""
    digest = sha256_file(archive)
    if pin_file.is_file():
        expected = pin_file.read_text(encoding="utf-8").split()[0].strip().lower()
        if expected != digest:
            raise BuildError(
                f"{archive.name} 的 sha256 与 pin 不一致：\n  期望 {expected}\n  实际 {digest}\n"
                "  可能是下载被篡改/缓存损坏；删掉缓存重下，确属官方更新再更新 pin。"
            )


def write_pin(archive: Path) -> Path:
    PINS_DIR.mkdir(parents=True, exist_ok=True)
    pin = PINS_DIR / f"{archive.name}.sha256"
    pin.write_text(f"{sha256_file(archive)}  {archive.name}\n", encoding="utf-8")
    return pin


def build_sdist_wheel(package: str, cache_dir: Path) -> Path:
    """把只发 sdist 的纯 Python 包在构建机上打成 wheel，返回 wheel 目录。

    这一步只在构建机（能联网、有 setuptools）发生；客户机永远只解包 wheel。
    """
    wheel_dir = cache_dir / "sdist-wheels"
    wheel_dir.mkdir(parents=True, exist_ok=True)
    pattern = package.replace("-", "_")
    existing = sorted(wheel_dir.glob(f"{pattern}-*.whl"))
    if not existing:
        src_dir = cache_dir / "sdist"
        src_dir.mkdir(parents=True, exist_ok=True)
        download = [
            sys.executable,
            "-m",
            "pip",
            "download",
            "--no-deps",
            "--no-binary=:all:",
            package,
            "-d",
            str(src_dir),
        ]
        print(f"拉取 {package} 源码包：" + " ".join(download))
        if subprocess.run(download, text=True).returncode != 0:
            raise BuildError(f"{package} 只有源码包，下载失败；离线环境请用 --wheels-dir 指定现成目录。")
        archives = sorted(src_dir.glob(f"{pattern}-*.tar.gz"))
        if not archives:
            raise BuildError(f"没找到 {package} 的源码包（{src_dir}）")
        build = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-build-isolation",
            "-w",
            str(wheel_dir),
            str(archives[-1]),
        ]
        print(f"在构建机上打成 wheel：" + " ".join(build))
        if subprocess.run(build, text=True).returncode != 0:
            raise BuildError(f"{package} 打 wheel 失败（构建机缺 setuptools/wheel？）")
        existing = sorted(wheel_dir.glob(f"{pattern}-*.whl"))
    if not existing:
        raise BuildError(f"{package} 打 wheel 后仍找不到产物（{wheel_dir}）")
    return wheel_dir


def wheel_contains(wheel: Path, suffix: str) -> bool:
    with zipfile.ZipFile(wheel) as archive:
        return any(name.endswith(suffix) for name in archive.namelist())


def verify_wheels(wheels_dir: Path) -> None:
    """构建侧的最后一道闸：缺包、或 wheel 里少了本机 DLL，就直接失败。

    这两类问题的表象都是"装完能启动但窗口起不来"，到客户机上才发现成本太高。
    """
    wheels = sorted(wheels_dir.glob("*.whl"))
    present = {wheel.name.split("-")[0].replace("_", "-").lower(): wheel for wheel in wheels}
    missing = [name for name in REQUIRED_WHEEL_DISTS if name.replace("_", "-").lower() not in present]
    if missing:
        raise BuildError(
            "离线依赖里缺：" + "、".join(missing) + "（桌面窗口会退化，甚至启动失败）"
        )
    for dist, suffix in REQUIRED_WHEEL_FILES:
        wheel = present[dist.replace("_", "-").lower()]
        if not wheel_contains(wheel, suffix):
            raise BuildError(f"{wheel.name} 里没有 {suffix}：这个 wheel 不是官方构建，换一个来源重试。")
    print(f"      校验通过：{len(wheels)} 个 wheel，含 WebView2 加载器与 pythonnet 运行时")


def ensure_wheels(cache_dir: Path, *, provided: Path | None = None, refresh: bool = False) -> Path:
    if provided is not None:
        if not provided.is_dir():
            raise BuildError(f"--wheels-dir 指向的目录不存在：{provided}")
        return provided
    requirements = REPO_ROOT / RUNTIME_REQUIREMENTS
    if not requirements.is_file():
        raise BuildError(f"缺少 {RUNTIME_REQUIREMENTS}")
    stamp_src = requirements.read_text(encoding="utf-8") + f"\n{PLATFORM_TAG}/{PYTHON_TAG}\n"
    stamp = hashlib.sha256(stamp_src.encode("utf-8")).hexdigest()[:16]
    target = cache_dir / f"wheels-{PLATFORM_TAG}-{PYTHON_TAG}-{stamp}"
    if refresh and target.is_dir():
        shutil.rmtree(target)
    if target.is_dir() and any(target.glob("*.whl")):
        print(f"复用已缓存的 wheel：{target}")
        return target
    target.mkdir(parents=True, exist_ok=True)

    # 只有 sdist 的纯 Python 包：先在本机打成 wheel，再作为本地索引参与解析
    local_indexes = [build_sdist_wheel(name, cache_dir) for name in SDIST_ONLY_PACKAGES]
    for wheel_dir in local_indexes:
        for wheel in sorted(wheel_dir.glob("*.whl")):
            shutil.copyfile(wheel, target / wheel.name)

    command = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--only-binary=:all:",
        "--platform",
        PLATFORM_TAG,
        "--python-version",
        PYTHON_TAG,
        "-r",
        str(requirements),
        "-d",
        str(target),
    ]
    for wheel_dir in local_indexes:
        command += ["--find-links", str(wheel_dir)]
    print("拉取 Windows wheel：" + " ".join(command))
    result = subprocess.run(command, text=True)
    if result.returncode != 0:
        raise BuildError(
            "pip download 失败。离线环境请用 --wheels-dir 指定现成目录；"
            "联网环境请检查 pip 是否可用、网络是否能访问 PyPI。"
        )

    # 目标平台的 sys_platform 标记在 Linux 构建机上不成立，Windows 专属依赖要显式补
    extra = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--only-binary=:all:",
        "--platform",
        PLATFORM_TAG,
        "--python-version",
        PYTHON_TAG,
        *WINDOWS_ONLY_PACKAGES,
        "-d",
        str(target),
    ]
    print("补拉 Windows 专属依赖：" + " ".join(extra))
    if subprocess.run(extra, text=True).returncode != 0:
        raise BuildError("Windows 专属依赖（pythonnet）拉取失败：桌面窗口会退化。")
    verify_wheels(target)
    return target


# ---------------------------------------------------------------------------
# 组包
# ---------------------------------------------------------------------------


def iter_source_files() -> list[Path]:
    """应用源码（相对仓库根），排除缓存与本地运行产物。"""
    picked: list[Path] = []
    for root_name in SRC_ROOTS:
        root = REPO_ROOT / root_name
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            relative = path.relative_to(REPO_ROOT)
            if any(part in EXCLUDE_DIRS for part in relative.parts):
                continue
            if path.suffix in EXCLUDE_SUFFIXES:
                continue
            picked.append(relative)
    for name in SRC_FILES:
        path = REPO_ROOT / name
        if path.is_file():
            picked.append(Path(name))
    return sorted(set(picked))


def copy_source_tree(destination: Path) -> list[str]:
    copied: list[str] = []
    for relative in iter_source_files():
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / relative, target)
        copied.append(str(relative).replace(os.sep, "/"))
    return copied


def unzip_python(python_zip: Path, destination: Path) -> str:
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(python_zip) as archive:
        archive.extractall(destination)
    stdlib = sorted(destination.glob("python3*.zip"))
    if not stdlib:
        raise BuildError(f"{python_zip.name} 里没有 python3xx.zip（不是官方嵌入式包？）")
    if not (destination / "python.exe").is_file():
        raise BuildError(f"{python_zip.name} 里没有 python.exe")
    return stdlib[0].name


def copy_windows_scripts(destination: Path) -> list[str]:
    copied: list[str] = []
    for name in ("setup.cmd", "setup.py"):
        source = WINDOWS_DIR / name
        if not source.is_file():
            raise BuildError(f"缺少安装脚本：{source}")
        text = source.read_text(encoding="utf-8")
        if name.endswith(".cmd"):
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        target = destination / name
        target.write_text(text, encoding="utf-8", newline="")
        copied.append(name)
    return copied


def build_manifest(payload: Path, *, version: str, python_version: str, stdlib_zip: str) -> dict:
    files: dict[str, str] = {}
    for path in sorted(payload.rglob("*")):
        if not path.is_file():
            continue
        if path.name == MANIFEST_NAME and path.parent == payload:
            continue
        relative = str(path.relative_to(payload)).replace(os.sep, "/")
        files[relative] = sha256_file(path)
    wheels = sorted(payload.glob("wheels/*.whl"))
    if not wheels:
        raise BuildError("payload/wheels 为空，安装会失败")
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "version": version,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "python": {
            "version": python_version,
            "stdlib_zip": stdlib_zip,
            "embed_archive": python_zip_name(python_version),
        },
        "platform": PLATFORM_TAG,
        "wheels": {wheel.name: sha256_file(wheel) for wheel in wheels},
        "files": files,
    }
    (payload / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def zip_setup(source: Path, target: Path) -> Path:
    """确定性打包：固定时间戳与顺序，同样输入得到同样的包（便于比对与缓存）。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(source.rglob("*")):
            if not path.is_file():
                continue
            relative = str(path.relative_to(source)).replace(os.sep, "/")
            info = zipfile.ZipInfo(relative, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, path.read_bytes())
    os.replace(tmp, target)
    return target


def assemble(
    *,
    version: str,
    out_dir: Path,
    cache_dir: Path,
    python_version: str,
    python_zip: Path | None = None,
    wheels_dir: Path | None = None,
    make_zip: bool = True,
) -> dict:
    for label, value in (("版本号", version), ("Python 版本", python_version)):
        if not value or not all(part.isalnum() or part in ".-_" for part in value):
            raise BuildError(f"{label}不合法：{value!r}")
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    staging = out_dir / f".staging-{version}"
    if staging.exists():
        shutil.rmtree(staging)
    payload = staging / "payload"
    payload.mkdir(parents=True)

    print(f"[1/5] 准备嵌入式 Python {python_version}")
    archive = ensure_python_zip(python_version, cache_dir, provided=python_zip)
    stdlib_zip = unzip_python(archive, payload / "python")

    print("[2/5] 准备离线依赖")
    wheels = ensure_wheels(cache_dir, provided=wheels_dir)
    wheel_target = payload / "wheels"
    wheel_target.mkdir()
    for wheel in sorted(wheels.glob("*.whl")):
        shutil.copyfile(wheel, wheel_target / wheel.name)
    wheel_total = sum(item.stat().st_size for item in wheel_target.glob("*.whl"))
    print(f"      {len(list(wheel_target.glob('*.whl')))} 个 wheel，{human(wheel_total)}")

    print("[3/5] 拷入程序文件")
    copied = copy_source_tree(payload / "src")
    (payload / "src" / "VERSION").write_text(version + "\n", encoding="utf-8")
    print(f"      {len(copied)} 个文件")

    print("[4/5] 写入清单与入口脚本")
    scripts = copy_windows_scripts(staging)
    (staging / "README-先读我.txt").write_text(
        README_TXT.replace("\n", "\r\n"), encoding="utf-8", newline=""
    )
    manifest = build_manifest(
        payload, version=version, python_version=python_version, stdlib_zip=stdlib_zip
    )

    print("[5/5] 打 zip")
    target = out_dir / f"AIInvoice-Setup-{version}.zip"
    if make_zip:
        zip_setup(staging, target)
        size = target.stat().st_size
        print(f"      产物：{target}（{human(size)}）")
    else:
        size = 0
        target = staging
        print(f"      已跳过打包，目录：{staging}")
    return {
        "version": version,
        "target": str(target),
        "size": size,
        "files": len(manifest["files"]),
        "wheels": len(manifest["wheels"]),
        "scripts": scripts,
        "staging": str(staging),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="build_bundle.py", description="组装 Windows 离线安装包")
    parser.add_argument("--version", required=True, help="安装包版本号，例如 1.0.0")
    parser.add_argument("--out", default=str(REPO_ROOT / "dist"), help="产物目录（默认 dist/）")
    parser.add_argument("--cache", default=str(REPO_ROOT / "dist" / ".cache"), help="下载缓存目录")
    parser.add_argument("--python-version", default=DEFAULT_PYTHON_VERSION)
    parser.add_argument("--python-zip", help="本地嵌入式 Python zip（离线构建用）")
    parser.add_argument("--wheels-dir", help="本地 wheel 目录（离线构建用）")
    parser.add_argument("--no-zip", action="store_true", help="只组目录，不打 zip（调试用）")
    parser.add_argument("--write-pin", action="store_true", help="把当前 python zip 的 sha256 写入 pin")
    args = parser.parse_args(argv)

    if not (REPO_ROOT / RUNTIME_REQUIREMENTS).is_file():
        print(f"缺少 {RUNTIME_REQUIREMENTS}，无法构建。", file=sys.stderr)
        return 2
    try:
        if args.write_pin:
            archive = ensure_python_zip(
                args.python_version,
                Path(args.cache),
                provided=Path(args.python_zip) if args.python_zip else None,
            )
            print(f"已写入 pin：{write_pin(archive)}")
            return 0
        result = assemble(
            version=args.version,
            out_dir=Path(args.out),
            cache_dir=Path(args.cache),
            python_version=args.python_version,
            python_zip=Path(args.python_zip) if args.python_zip else None,
            wheels_dir=Path(args.wheels_dir) if args.wheels_dir else None,
            make_zip=not args.no_zip,
        )
    except BuildError as exc:
        print(f"构建失败：{exc}", file=sys.stderr)
        return 2
    print("完成：" + json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
