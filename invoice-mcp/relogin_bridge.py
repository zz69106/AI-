"""自动重登的桥接模块 —— 给 lemoncli MCP 用。

为什么用 subprocess 而不是直接 import：
    auto_relogin 基于 Playwright 的同步 API，会阻塞几十秒到几分钟。
    MCP 工具是同步函数，如果直接 import 调用，会把整个 MCP 进程卡死，
    连别的工具都调不了。
    subprocess 把它隔离到独立进程，MCP 侧只是等一个子进程结束。

接口：
    relogin_for_seller(uscc, timeout=300) -> dict
        返回 {"ok": bool, "message": str, "elapsed": float, "raw": {...}}
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

# auto_relogin.py 所在目录
RELONGIN_DIR = Path(r"<INSTALL_ROOT>\code-receiver")
RELONGIN_SCRIPT = RELONGIN_DIR / "auto_relogin.py"


def _python_exe() -> str:
    """用当前进程的 Python（保证 Playwright 在同一环境）。"""
    import sys

    return sys.executable or "python"


def available() -> tuple[bool, str]:
    """检查重登能力是否就绪。"""
    if not RELONGIN_SCRIPT.exists():
        return False, f"找不到 {RELONGIN_SCRIPT}"
    try:
        import playwright  # noqa: F401
    except Exception as exc:
        return False, f"playwright 未安装：{exc}"
    return True, ""


def relogin_for_seller(uscc: str, timeout: float = 300) -> dict:
    """对指定企业做一次税局实名重登。

    timeout 建议 >= 300 秒：等短信最多 150 秒，加上浏览器操作和保存。
    """
    ok, why = available()
    if not ok:
        return {"ok": False, "message": why, "elapsed": 0.0, "raw": None}

    if not uscc:
        return {"ok": False, "message": "缺少企业税号", "elapsed": 0.0, "raw": None}

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    cmd = [_python_exe(), str(RELONGIN_SCRIPT), "--uscc", uscc, "--quiet"]
    try:
        p = subprocess.run(
            cmd,
            cwd=str(RELONGIN_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "message": f"重登超时（{timeout:.0f}s）",
            "elapsed": timeout,
            "raw": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "message": f"启动重登进程失败：{type(exc).__name__}: {exc}",
            "elapsed": 0.0,
            "raw": None,
        }

    stdout = p.stdout or ""
    # 脚本最后会打印一段 JSON
    data = None
    start = stdout.find("{")
    while start >= 0:
        for end in range(len(stdout), start, -1):
            if stdout[end - 1] != "}":
                continue
            try:
                data = json.loads(stdout[start:end])
                break
            except Exception:
                continue
        if data is not None:
            break
        start = stdout.find("{", start + 1)

    if data is None:
        return {
            "ok": False,
            "message": f"重登进程没有返回可解析结果（exit={p.returncode}）",
            "elapsed": 0.0,
            "raw": {"stdout": stdout[-800:], "stderr": (p.stderr or "")[-800:]},
        }

    return {
        "ok": bool(data.get("ok")),
        "message": str(data.get("message", "")),
        "elapsed": float(data.get("elapsed", 0.0) or 0.0),
        "status": data.get("status", ""),
        "steps": data.get("steps", []),
        "raw": data,
    }


if __name__ == "__main__":
    import sys

    uscc = sys.argv[1] if len(sys.argv) > 1 else "<USCC>"
    print(json.dumps(relogin_for_seller(uscc), ensure_ascii=False, indent=1))
