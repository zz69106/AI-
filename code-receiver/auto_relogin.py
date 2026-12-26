"""按需重登 —— 指定企业税号，自动完成税局实名验证登录。

设计思路（按需触发，不做定时巡逻）：
    开票接口返回「登录失效」时才调用本模块，只处理那一家企业。

完整流程：
    ① 确保 Chrome 常驻（没开就自动拉起，独立进程）
    ② 打开柠檬云 workspace（柠檬云本身登录失效就用账号密码重登）
    ③ 按企业税号定位到那一行，点「编辑」
    ④ 点「验证登录」→ 记录时间戳 → 税局发短信
    ⑤ 从本机验证码接收器取码（Air724UG → 花生壳 → 8001）
    ⑥ 填入验证码 → 点「提交验证」
    ⑦ 检测「验证通过」→ 点「保存」
    ⑧ 回列表确认状态变成「登录有效」

作为模块使用：
    from auto_relogin import relogin
    r = relogin("<USCC>")
    if r["ok"]:
        print("重登成功，耗时", r["elapsed"], "秒")

命令行：
    python auto_relogin.py --uscc <USCC>
    python auto_relogin.py --uscc <USCC> --verbose
    python auto_relogin.py --status            只看当前状态，不登录
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
PROFILE_DIR = ROOT / "chrome_profile"
CRED_FILE = ROOT / "credentials.local.json"
DUMP_ROOT = ROOT / "dump"

CDP_PORT = 9222
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
RECEIVER = "http://127.0.0.1:8001"

HOME = "https://www.nmy.cn/"
WORKSPACE = "https://www.nmy.cn/workspace"

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

# 时间预算
CODE_TIMEOUT = 150        # 等短信最长秒数
VERIFY_TIMEOUT = 40       # 提交后等结果
SAVE_TIMEOUT = 30


def _stamp() -> str:
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _log(msg: str, verbose: bool = True) -> None:
    if verbose:
        print(f"[relogin] {msg}", flush=True)


# ------------------------------------------------------------------ Chrome

def cdp_alive() -> bool:
    try:
        with urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def ensure_chrome(verbose: bool = True) -> bool:
    """确保有一个带调试端口的 Chrome 在跑。没有就独立拉起。"""
    if cdp_alive():
        return True

    exe = next((p for p in CHROME_CANDIDATES if Path(p).exists()), "")
    if not exe:
        _log("找不到 Chrome", verbose)
        return False

    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    args = [
        exe,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        WORKSPACE,
    ]
    _log("Chrome 未运行，启动中...", verbose)

    # 关键：用 DETACHED_PROCESS 让它完全脱离父进程，
    # 这样本脚本退出、崩溃或被 kill 都不会带走浏览器。
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(
            args,
            creationflags=flags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            close_fds=True,
        )
    except Exception as exc:
        _log(f"启动失败：{exc}", verbose)
        return False

    for _ in range(30):
        time.sleep(1)
        if cdp_alive():
            _log("Chrome 已就绪", verbose)
            return True
    _log("Chrome 启动超时", verbose)
    return False


# ------------------------------------------------------------------ 取码

def fetch_code(since: str) -> str:
    url = f"{RECEIVER}/latest"
    if since:
        url += f"?since={since}"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            d = json.loads(r.read().decode())
        return str(d.get("code", "")) if d.get("ok") else ""
    except Exception:
        return ""


def wait_code(since: str, timeout: float, verbose: bool = True) -> str:
    deadline = time.time() + timeout
    n = 0
    while time.time() < deadline:
        n += 1
        code = fetch_code(since)
        if code:
            return code
        if n % 5 == 0:
            _log(f"  等验证码 {int(time.time() - (deadline - timeout))}s...", verbose)
        time.sleep(2)
    return ""


# ------------------------------------------------------------------ 登录态

def is_logged_in(page) -> bool:
    try:
        if "/workspace" not in page.url:
            return False
        if "开放平台_免费接入" in page.title():
            return False
        return True
    except Exception:
        return False


def load_cred() -> tuple[str, str]:
    phone = os.environ.get("NMY_PHONE", "")
    pwd = os.environ.get("NMY_PASS", "")
    if (not phone or not pwd) and CRED_FILE.exists():
        try:
            d = json.loads(CRED_FILE.read_text(encoding="utf-8"))
            phone = phone or str(d.get("phone", ""))
            pwd = pwd or str(d.get("password", ""))
        except Exception:
            pass
    return phone, pwd


def ensure_nmy_login(page, verbose: bool = True) -> bool:
    """确保柠檬云本身已登录（不是税局，是柠檬云账号）。"""
    try:
        page.goto(WORKSPACE, wait_until="domcontentloaded", timeout=45000)
    except Exception:
        pass
    page.wait_for_timeout(3500)
    if is_logged_in(page):
        return True

    phone, pwd = load_cred()
    if not phone or not pwd:
        _log("柠檬云登录态失效，且没有可用账号密码", verbose)
        return False

    _log("柠檬云登录态失效，用账号密码重登", verbose)
    try:
        page.goto(HOME, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
    except Exception:
        return False

    # 等登录框
    ok = False
    for _ in range(12):
        try:
            if page.locator("#userName").count() > 0:
                ok = True
                break
        except Exception:
            pass
        try:
            page.get_by_role("button", name="登录").first.click(timeout=2000)
        except Exception:
            pass
        page.wait_for_timeout(1000)

    if not ok:
        _log("柠檬云登录框没出现", verbose)
        return False

    try:
        page.fill("#userName", phone, timeout=8000)
        page.fill("#password", pwd, timeout=8000)
        boxes = page.locator("input[type=checkbox]")
        for i in range(boxes.count()):
            try:
                b = boxes.nth(i)
                if b.is_visible() and not b.is_checked():
                    b.check(force=True, timeout=2000)
                    break
            except Exception:
                continue
        page.click("#btn_login", timeout=6000)
    except Exception as exc:
        _log(f"柠檬云登录失败：{exc}", verbose)
        return False

    for _ in range(15):
        page.wait_for_timeout(1500)
        if is_logged_in(page):
            _log("柠檬云登录成功", verbose)
            return True
        try:
            for sel in ('text=控制台', 'a[href="/workspace/"]'):
                loc = page.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.click(timeout=2000)
                    break
        except Exception:
            pass
    return is_logged_in(page)


# ------------------------------------------------------------------ 企业行

FIND_ROW_JS = """
(uscc) => {
  // 和 READ_STATUS_JS 用完全一致的定位：找「含该税号 + 含状态词 + 不混其他税号」的最小容器，
  // 然后在这个容器里找编辑按钮。两处逻辑必须一致，否则会出现
  // 「状态能读到但按钮找不到」的错位。
  const STATE = ['登录有效', '登录失效'];
  let best = null, bestLen = Infinity;
  for (const el of document.querySelectorAll('*')) {
    const t = el.innerText;
    if (!t || t.length > 800) continue;
    if (!t.includes(uscc)) continue;
    if (!STATE.some(k => t.includes(k))) continue;
    const hits = [...new Set(t.match(/[0-9A-Z]{18}/g) || [])];
    if (hits.length > 1) continue;          // 混了多家企业
    if (t.length < bestLen) { best = el; bestLen = t.length; }
  }
  if (!best) {
    return {found: false, reason: 'no_single_company_container'};
  }
  const btn = best.querySelector('button.icon-button--edit');
  if (!btn) {
    return {found: false, reason: 'container_has_no_edit_button',
            text: (best.innerText || '').slice(0, 160).replace(/\\n/g, ' | ')};
  }
  const r = btn.getBoundingClientRect();
  return {
    found: true,
    x: Math.round(r.x), y: Math.round(r.y),
    w: Math.round(r.width), h: Math.round(r.height),
    textLen: bestLen,
  };
}
"""

# 读某企业的状态：取「含该税号、含状态词、不含其他税号」的最小容器
READ_STATUS_JS = """
(uscc) => {
  const STATE = ['登录有效', '登录失效'];
  const isUscc = s => /^[0-9A-Z]{18}$/.test(s);
  let best = null, bestLen = Infinity;
  for (const el of document.querySelectorAll('*')) {
    const t = el.innerText;
    if (!t || t.length > 800) continue;
    if (!t.includes(uscc)) continue;
    if (!STATE.some(k => t.includes(k))) continue;
    const found = (t.match(/[0-9A-Z]{18}/g) || []).filter(isUscc);
    const others = found.filter(x => x !== uscc);
    if (others.length > 0) continue;
    if (t.length < bestLen) { best = el; bestLen = t.length; }
  }
  if (!best) return '';
  const t = best.innerText;
  return t.includes('登录有效') ? '登录有效' : '登录失效';
}
"""


def find_edit_button(page, uscc: str):
    """按税号找到那一行的编辑按钮，返回 Playwright locator。"""
    info = page.evaluate(FIND_ROW_JS, uscc)
    if not info.get("found"):
        return None, info

    edits = page.locator("button.icon-button--edit")
    n = edits.count()
    for i in range(n):
        try:
            box = edits.nth(i).bounding_box()
            if not box:
                continue
            if (
                abs(box["x"] - info["x"]) <= 3
                and abs(box["y"] - info["y"]) <= 3
            ):
                return edits.nth(i), info
        except Exception:
            continue
    return None, info


def ensure_clean_list(page, uscc: str, verbose: bool = True) -> bool:
    """确保页面处于「干净的企业列表」状态，能读到 uscc 的状态。

    踩过的坑：上一次操作留下未关闭的编辑弹窗，会挡住列表，
    导致 read_status 返回空、find_edit_button 找不到行。
    这里做最多 3 轮：关弹窗 → 读状态 → 不行就刷新页面。
    """
    for attempt in range(3):
        # 关掉任何残留弹窗
        try:
            for _ in range(3):
                if page.locator(".dialog-close").count() > 0:
                    page.locator(".dialog-close").first.click(timeout=2500)
                    page.wait_for_timeout(700)
                else:
                    break
        except Exception:
            pass

        try:
            st = page.evaluate(READ_STATUS_JS, uscc)
        except Exception:
            st = ""

        if st:
            if attempt > 0:
                _log(f"  第 {attempt+1} 轮恢复正常", verbose)
            return True

        _log(f"  页面状态不干净（读不到状态），第 {attempt+1} 轮刷新重试", verbose)
        try:
            page.reload(wait_until="domcontentloaded", timeout=45000)
        except Exception:
            try:
                page.goto(WORKSPACE, wait_until="domcontentloaded", timeout=45000)
            except Exception:
                pass
        page.wait_for_timeout(3500)

    return False


def read_status(page, uscc: str) -> str:
    """读某企业当前的税务信息状态。"""
    try:
        return page.evaluate(READ_STATUS_JS, uscc) or ""
    except Exception:
        return ""


# ------------------------------------------------------------------ 主流程

def relogin(uscc: str, verbose: bool = True, dry: bool = False) -> dict:
    """对指定企业做一次税局实名重登。返回结构化结果。"""
    started = time.time()
    result = {
        "ok": False,
        "uscc": uscc,
        "message": "",
        "steps": [],
        "elapsed": 0.0,
    }

    def step(name: str, ok: bool, detail: str = "") -> None:
        result["steps"].append({"step": name, "ok": ok, "detail": detail})
        _log(f"{'✓' if ok else '✗'} {name}{(' — ' + detail) if detail else ''}", verbose)

    # ① Chrome
    if not ensure_chrome(verbose):
        step("确保 Chrome 运行", False, "启动失败")
        result["message"] = "Chrome 不可用"
        result["elapsed"] = round(time.time() - started, 1)
        return result
    step("确保 Chrome 运行", True)

    out_dir = DUMP_ROOT / f"relogin-{_stamp()}"
    out_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(CDP_URL)
        except Exception as exc:
            step("连接 Chrome", False, str(exc))
            result["message"] = f"CDP 连接失败：{exc}"
            result["elapsed"] = round(time.time() - started, 1)
            return result
        step("连接 Chrome", True)

        ctx = browser.contexts[0] if browser.contexts else None
        if ctx is None:
            step("获取浏览器上下文", False)
            browser.close()
            result["message"] = "没有浏览器上下文"
            result["elapsed"] = round(time.time() - started, 1)
            return result

        page = next(
            (pg for pg in ctx.pages if "/workspace" in pg.url),
            ctx.pages[0] if ctx.pages else ctx.new_page(),
        )

        # ② 柠檬云登录态
        if not ensure_nmy_login(page, verbose):
            step("柠檬云登录态", False, "无法进入 workspace")
            result["message"] = "柠檬云未登录且无法自动登录"
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result
        step("柠檬云登录态", True)

        # 关掉可能残留的弹窗，并确保列表可读
        if not ensure_clean_list(page, uscc, verbose):
            step("准备列表页", False, "刷新多次仍读不到该企业状态")
            result["message"] = "页面状态异常，读不到该企业"
            try:
                page.screenshot(path=str(out_dir / "0-list-dirty.png"), full_page=False)
            except Exception:
                pass
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result
        step("准备列表页", True)

        cur = read_status(page, uscc)
        _log(f"当前状态：{cur or '(未知)'}", verbose)
        if cur == "登录有效":
            step("检查当前状态", True, "已经是登录有效，无需重登")
            result["ok"] = True
            result["message"] = "already_valid"
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result

        # ③ 找企业行
        btn, info = find_edit_button(page, uscc)
        if btn is None:
            step("定位企业行", False, f"没找到含 {uscc} 的行：{info}")
            result["message"] = "找不到该企业"
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result
        step("定位企业行", True, f"按钮位置 {info.get('x')},{info.get('y')}")

        # ④ 点编辑
        try:
            btn.click(timeout=8000)
            page.wait_for_timeout(2500)
        except Exception as exc:
            step("点击编辑", False, str(exc))
            result["message"] = "点编辑失败"
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result
        if page.locator(".dialog-close").count() == 0:
            step("点击编辑", False, "弹窗没打开")
            result["message"] = "编辑弹窗未打开"
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result
        step("点击编辑", True)

        try:
            page.screenshot(path=str(out_dir / "1-dialog.png"), full_page=False)
        except Exception:
            pass

        # 已经有验证码输入框？说明之前点过
        has_code_input = page.locator("input[placeholder='请输入短信验证码']").count() > 0

        if not has_code_input:
            # ⑤ 点「验证登录」
            verify_btn = page.get_by_role("button", name="验证登录")
            if verify_btn.count() == 0:
                verify_btn = page.locator("button.ghost-mini").filter(
                    has_text="验证登录"
                )
            if verify_btn.count() == 0:
                step("点击验证登录", False, "找不到按钮")
                result["message"] = "找不到「验证登录」按钮"
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result

            mark = _now_iso()
            _log(f"点「验证登录」，记录时间 {mark}", verbose)
            try:
                verify_btn.first.click(timeout=8000)
            except Exception as exc:
                step("点击验证登录", False, str(exc))
                result["message"] = "点验证登录失败"
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result

            # 点完后有两种可能：
            #   A. 需要短信 → 出现「请输入短信验证码」输入框
            #   B. 凭据已保存且有效 → 直接显示「验证通过」，不发短信
            appeared = False
            direct_pass = False
            for _ in range(15):
                page.wait_for_timeout(1000)
                if page.locator("input[placeholder='请输入短信验证码']").count() > 0:
                    appeared = True
                    break
                try:
                    txt = page.evaluate("() => document.body.innerText") or ""
                except Exception:
                    txt = ""
                if "验证通过" in txt:
                    direct_pass = True
                    break

            if direct_pass:
                step("点击验证登录", True, "凭据有效，直接验证通过（未发短信）")
                mark = ""            # 不需要取码
            elif appeared:
                step("点击验证登录", True, "已触发短信，等待验证码")
            else:
                step("点击验证登录", False, "既没出现验证码框，也没显示验证通过")
                result["message"] = "验证登录后既无验证码框也无通过提示"
                try:
                    page.screenshot(path=str(out_dir / "2-no-input.png"), full_page=False)
                except Exception:
                    pass
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result
        else:
            mark = _now_iso()
            step("点击验证登录", True, "输入框已存在，跳过点击")

        # ⑥ 取验证码（只有真正发了短信才走这步）
        if mark:
            _log(f"等待短信验证码（最多 {CODE_TIMEOUT}s）...", verbose)
            code = wait_code(mark, CODE_TIMEOUT, verbose)
            if not code:
                step("接收短信验证码", False, "超时")
                result["message"] = "没收到短信验证码"
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result
            step("接收短信验证码", True, f"验证码 {code}")

            # ⑦ 填入并提交
            try:
                page.fill("input[placeholder='请输入短信验证码']", code, timeout=8000)
                page.wait_for_timeout(500)
            except Exception as exc:
                step("填入验证码", False, str(exc))
                result["message"] = "填验证码失败"
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result

            submit = page.get_by_role("button", name="提交验证")
            if submit.count() == 0:
                step("提交验证", False, "找不到按钮")
                result["message"] = "找不到「提交验证」按钮"
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result

            try:
                submit.first.click(timeout=8000)
            except Exception as exc:
                step("提交验证", False, str(exc))
                result["message"] = "点提交验证失败"
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result

            # 等「验证通过」
            passed = False
            deadline = time.time() + VERIFY_TIMEOUT
            while time.time() < deadline:
                page.wait_for_timeout(1500)
                try:
                    txt = page.evaluate("() => document.body.innerText") or ""
                except Exception:
                    txt = ""
                if "验证通过" in txt:
                    passed = True
                    break
                if "验证码错误" in txt or "验证失败" in txt or "已失效" in txt:
                    break

            if not passed:
                step("提交验证", False, "未检测到验证通过")
                result["message"] = "验证未通过（可能验证码错误或已过期）"
                try:
                    page.screenshot(path=str(out_dir / "3-verify-fail.png"), full_page=False)
                except Exception:
                    pass
                browser.close()
                result["elapsed"] = round(time.time() - started, 1)
                return result
            step("提交验证", True, "验证通过")
        else:
            step("接收短信验证码", True, "跳过（凭据直接验证通过）")
            step("提交验证", True, "跳过")

        # ⑧ 保存
        save = page.get_by_role("button", name="保存")
        if save.count() == 0:
            step("点击保存", False, "找不到按钮")
            result["message"] = "找不到「保存」按钮"
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result

        try:
            save.first.click(timeout=8000)
        except Exception as exc:
            step("点击保存", False, str(exc))
            result["message"] = "点保存失败"
            browser.close()
            result["elapsed"] = round(time.time() - started, 1)
            return result

        closed = False
        deadline = time.time() + SAVE_TIMEOUT
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            if page.locator(".dialog-close").count() == 0:
                closed = True
                break
        step("点击保存", closed, "弹窗已关闭" if closed else "弹窗仍开着")

        # ⑨ 回列表确认
        page.wait_for_timeout(2500)
        final = read_status(page, uscc)
        step("确认状态", final == "登录有效", f"当前：{final or '(未知)'}")

        result["ok"] = final == "登录有效"
        result["message"] = "ok" if result["ok"] else f"状态仍为 {final}"
        result["status"] = final

        try:
            page.screenshot(path=str(out_dir / "4-final.png"), full_page=False)
        except Exception:
            pass

        browser.close()  # 只断连接，浏览器不动

    result["elapsed"] = round(time.time() - started, 1)
    return result


def status_only(uscc: str) -> dict:
    """只读状态，不做登录。"""
    if not cdp_alive():
        return {"ok": False, "message": "Chrome 未运行"}
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        ctx = browser.contexts[0]
        page = next(
            (pg for pg in ctx.pages if "/workspace" in pg.url),
            ctx.pages[0] if ctx.pages else ctx.new_page(),
        )
        if not ensure_nmy_login(page, verbose=False):
            browser.close()
            return {"ok": False, "message": "柠檬云未登录"}
        st = read_status(page, uscc)
        browser.close()
        return {"ok": True, "uscc": uscc, "status": st}


def main() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--uscc", required=False, default="", help="企业统一社会信用代码")
    ap.add_argument("--status", action="store_true", help="只看状态")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    if not args.uscc:
        print("需要 --uscc")
        return 2

    if args.status:
        r = status_only(args.uscc)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if r.get("ok") else 1

    r = relogin(args.uscc, verbose=not args.quiet)
    print()
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
