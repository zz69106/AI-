#!/usr/bin/env python
"""取码器 —— 从本地验证码接收器读取短信验证码。

数据链路：
    Air724UG 短信模块 → 花生壳 → 本机 8001 接收器 → 本脚本

用法（命令行）：
    python get_code.py                      立即取最新一条验证码
    python get_code.py --wait               等待新验证码（默认最多 180 秒）
    python get_code.py --wait --timeout 300 等更久
    python get_code.py --wait --json        等待并输出完整 JSON
    python get_code.py --fake               发一条假短信测试链路
    python get_code.py --show               查看接收器状态

作为模块使用（给 Playwright 脚本调用）：
    from get_code import wait_for_code

    # 点击「获取验证码」之前记下时间
    mark = now_iso()

    # ... 点击按钮 ...

    # 阻塞等待新码（不会拿到 mark 之前的旧码）
    code = wait_for_code(timeout=180, since=mark)
    if not code:
        raise RuntimeError("等待验证码超时")
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:8001"

# 验证码有效期通常 5 分钟，超过这个年龄就认为可能已过期
DEFAULT_MAX_AGE_SECONDS = 240


# ------------------------------------------------------------------ 工具

def now_iso() -> str:
    """当前时间，格式和接收器一致（精确到秒）。"""
    return datetime.datetime.now().isoformat(timespec="seconds")


def _http_get(url: str, timeout: float = 5.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.read().decode("utf-8")
    except Exception:
        return None


def _http_post(url: str, payload: dict, timeout: float = 8.0):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8")
    except Exception as e:
        return f"ERROR: {e}"


# ------------------------------------------------------------------ 核心

def get_latest(base: str = DEFAULT_BASE, since: str | None = None) -> dict | None:
    """立即取最新验证码，取不到返回 None。"""
    url = f"{base.rstrip('/')}/latest"
    if since:
        url += f"?since={since}"
    raw = _http_get(url)
    if not raw:
        return None
    try:
        d = json.loads(raw)
    except Exception:
        return None
    return d if d.get("ok") else None


def wait_for_code(
    timeout: float = 180,
    since: str | None = None,
    base: str = DEFAULT_BASE,
    interval: float = 2.0,
    max_age: float = DEFAULT_MAX_AGE_SECONDS,
    lookback: float = 0,
    verbose: bool = True,
) -> str:
    """阻塞等待验证码，返回验证码字符串；超时或过期返回空字符串。

    参数
    ----
    timeout : 最多等多少秒
    since   : 只要这个时间之后收到的短信。不传则用「现在」（即只认新码）
    interval: 轮询间隔秒数
    max_age : 拿到的验证码如果比现在还早这么多秒，视为可能过期，跳过
    lookback: 把 since 往前推多少秒，用于容忍"短信比脚本稍早到达"。
              默认 0 —— 宁可超时也不要拿到上一次的旧码。

    两种典型用法
    ------------
    ① 程序驱动（推荐，最准）
         mark = now_iso()      # 点「获取验证码」之前
         ... 点按钮 ...
         code = wait_for_code(since=mark)

    ② 命令行手动
         python get_code.py --wait       # 然后去点按钮
         （此时 since = 脚本启动时刻，只认之后的短信）
    """
    if since is None:
        since = (
            datetime.datetime.now() - datetime.timedelta(seconds=lookback)
        ).isoformat(timespec="seconds")

    deadline = time.time() + timeout
    attempts = 0

    if verbose:
        print(f"[取码] 开始等待，since={since}，最多 {timeout:.0f} 秒", flush=True)

    while time.time() < deadline:
        attempts += 1
        hit = get_latest(base, since)
        if hit:
            age = _age_seconds(hit.get("time", ""))
            if age is not None and age > max_age:
                if verbose:
                    print(
                        f"[取码] 跳过一条可能过期的码（{age:.0f} 秒前收到）",
                        flush=True,
                    )
                # 把 since 推到这条之后，避免反复拿到它
                since = hit.get("time", since)
                time.sleep(interval)
                continue

            if verbose:
                print(
                    f"[取码] ✅ 拿到验证码 {hit['code']}"
                    f"（{hit.get('time', '')}，规则 {hit.get('rule', '')}）",
                    flush=True,
                )
            return str(hit["code"])

        time.sleep(interval)

    if verbose:
        print(f"[取码] ❌ 超时，{attempts} 次轮询没等到验证码", flush=True)
    return ""


def _age_seconds(iso_time: str) -> float | None:
    if not iso_time:
        return None
    try:
        t = datetime.datetime.fromisoformat(iso_time)
    except Exception:
        return None
    return (datetime.datetime.now() - t).total_seconds()


# ------------------------------------------------------------------ 辅助

def show_status(base: str = DEFAULT_BASE) -> None:
    """打印接收器最近一条状态。"""
    hit = get_latest(base, None)
    if not hit:
        print("接收器上没有验证码记录")
        print(f"（检查 {base}/ 是否能打开）")
        return
    print("最近一条验证码：")
    print(f"  验证码 : {hit.get('code')}")
    print(f"  时间   : {hit.get('time')}")
    print(f"  规则   : {hit.get('rule')}")
    text = (hit.get("text") or "").replace("\n", " | ")
    print(f"  原文   : {text[:300]}")


def send_fake(text: str = "", base: str = DEFAULT_BASE) -> None:
    """往接收器发一条假短信，用来验证链路。"""
    if not text:
        code = f"{int(time.time()) % 1000000:06d}"
        text = f"【测试】您的验证码是：{code}（有效期5分钟），请勿泄露给他人。"
    payload = {"title": "SMS", "desp": text}
    print(f"发送假短信到 {base}/webhook/sms ...")
    print("  内容:", text)
    print("  响应:", _http_post(f"{base}/webhook/sms", payload))
    time.sleep(0.5)
    hit = get_latest(base, None)
    if hit:
        print(f"✅ 链路正常，提取到验证码：{hit['code']}")
    else:
        print("❌ 发出去了但没取到码，检查接收器")


# ------------------------------------------------------------------ CLI

def main() -> int:
    ap = argparse.ArgumentParser(
        description="从本地验证码接收器读取短信验证码",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例：
   python get_code.py                    立即取最新一条
   python get_code.py --wait             等待新验证码（最多180秒）
   python get_code.py --wait --timeout 300 --json
   python get_code.py --fake             发假短信验证链路
   python get_code.py --show             看接收器状态
""",
    )
    ap.add_argument("--base", default=DEFAULT_BASE, help=f"接收器地址，默认 {DEFAULT_BASE}")
    ap.add_argument("--wait", action="store_true", help="阻塞等待新验证码")
    ap.add_argument("--timeout", type=float, default=180, help="等待超时秒数，默认 180")
    ap.add_argument("--since", default=None, help="只要该时间之后的短信，如 2026-12-12T15:36:00")
    ap.add_argument("--interval", type=float, default=2.0, help="轮询间隔秒数，默认 2")
    ap.add_argument("--lookback", type=float, default=0, help="把 since 往前推几秒，默认 0（只认新码）")
    ap.add_argument("--json", action="store_true", help="输出完整 JSON")
    ap.add_argument("--fake", action="store_true", help="发一条假短信测试链路")
    ap.add_argument("--fake-text", default="", help="配合 --fake 指定短信内容")
    ap.add_argument("--show", action="store_true", help="显示接收器状态")
    args = ap.parse_args()

    if args.show:
        show_status(args.base)
        return 0

    if args.fake:
        send_fake(args.fake_text, args.base)
        return 0

    if args.wait:
        code = wait_for_code(
            timeout=args.timeout,
            since=args.since,
            base=args.base,
            interval=args.interval,
            lookback=args.lookback,
        )
        if not code:
            if args.json:
                print(json.dumps({"ok": False, "code": ""}, ensure_ascii=False))
            return 1
        if args.json:
            hit = get_latest(args.base, None)
            print(json.dumps(hit or {"ok": True, "code": code}, ensure_ascii=False))
        else:
            print(code)
        return 0

    # 默认：立即取
    hit = get_latest(args.base, args.since)
    if not hit:
        if args.json:
            print(json.dumps({"ok": False, "code": ""}, ensure_ascii=False))
        else:
            print("没取到验证码", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(hit, ensure_ascii=False))
    else:
        print(hit["code"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
