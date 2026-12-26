"""lemoncli-mcp — 把柠檬云「全场景开票」官方 CLI 包装成 MCP 工具。

设计原则：
1. 底层完全交给官方 skill-launcher / invoice-assistant，不自己拼 HTTP。
2. 销售方（seller）必须每次显式给出，工具不做默认值猜测。
3. 开票分两阶段：draft（只出预览）→ confirm（凭 task_file 提交）。
4. 不做任何金额心算，金额/税额由官方 CLI 校验。

启动环境变量（LangBot 的 MCP stdio 配置里填）：
  LEMON_LAUNCHER   skill-launcher.exe 的绝对路径
  LEMON_RUNTIME    runtime 解压目录（含 bin/invoice-assistant_windows_amd64.exe）
  LEMON_WORKSPACE  工作区目录
  LEMON_CACHE      cache 目录
  LEMON_API_KEY    柠檬云 API Key
  LEMON_TARGET_VERSION  默认 0.1.10
"""

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("lemoncli")

# 官方 CLI 会读写同一个 workspace，并发调用会互相干扰，串行化
_CLI_LOCK = threading.Lock()

# 柠檬云接口对 preflight 有频率限制（连续调用会返回「重复请求过于频繁」），做 5 分钟缓存
_SELLERS_CACHE = {"ts": 0.0, "items": []}
_CACHE_TTL = 300

# 全局请求节流：两次 CLI 调用之间至少间隔这么久，避免触发 42902 限流
_MIN_INTERVAL = 3.0
_LAST_CALL = {"ts": 0.0}

# 42902 = 重复请求过于频繁（限流），不是业务失败
RATE_LIMIT_CODES = {42902, 42901, 429}


# ---------------------------------------------------------------- 配置

def _cfg() -> dict:
    d = {
        "launcher": os.environ.get("LEMON_LAUNCHER", ""),
        "runtime": os.environ.get("LEMON_RUNTIME", ""),
        "workspace": os.environ.get("LEMON_WORKSPACE", ""),
        "cache": os.environ.get("LEMON_CACHE", ""),
        "api_key": os.environ.get("LEMON_API_KEY", ""),
        "version": os.environ.get("LEMON_TARGET_VERSION", "0.1.10"),
    }
    missing = [k for k, v in d.items() if not v and k != "version"]
    if missing:
        raise RuntimeError(f"缺少环境变量：{', '.join('LEMON_' + m.upper() for m in missing)}")
    return d


def _launcher_ok() -> str:
    """运行前自检，返回空字符串表示正常，否则返回错误说明。"""
    try:
        c = _cfg()
    except Exception as e:
        return str(e)
    for key, label in (("launcher", "LEMON_LAUNCHER"), ("runtime", "LEMON_RUNTIME")):
        p = Path(c[key])
        if not p.exists():
            return f"{label} 路径不存在：{p}"
    return ""


def _run(args: list, timeout: int = 240):
    """调用官方 CLI。stdout / stderr 分开收（官方文档要求）。"""
    c = _cfg()
    cmd = [
        c["launcher"], "run",
        "--workspace", c["workspace"],
        "--cache-dir", c["cache"],
        "--target-version", c["version"],
        "--runtime-dir", c["runtime"],
        "--",
    ] + args
    try:
        with _CLI_LOCK:
            # 全局节流：距上次调用不足 _MIN_INTERVAL 秒就先等
            gap = time.time() - _LAST_CALL["ts"]
            if gap < _MIN_INTERVAL:
                time.sleep(_MIN_INTERVAL - gap)
            p = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
            _LAST_CALL["ts"] = time.time()
        return p.returncode, p.stdout or "", p.stderr or ""
    except subprocess.TimeoutExpired:
        _LAST_CALL["ts"] = time.time()
        return -1, "", f"命令超时（{timeout}s）"


def _stdout_json(stdout: str):
    """CLI 有时直接输出 JSON，有时前面混着提示文字，尽量取第一段完整 JSON。"""
    s = stdout.strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        pass
    start = s.find("{")
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[start:i + 1])
                except Exception:
                    return None
    return None


_TASK_RE = re.compile(r"任务状态已保存到\s+(\S+\.json)")


def _extract_task_path(stdout: str) -> str:
    m = _TASK_RE.search(stdout)
    if m:
        return m.group(1).strip()
    # 兜底：读工作区的 current-task-path.json
    c = _cfg()
    cur = Path(c["workspace"]) / "invoice-issue" / "tasks" / "current-task-path.json"
    if cur.exists():
        try:
            return json.loads(cur.read_text(encoding="utf-8")).get("task_file_path", "")
        except Exception:
            return ""
    return ""


def _is_rate_limited(*texts) -> bool:
    """判断输出里是否出现限流特征（42902 / 重复请求过于频繁）。"""
    for t in texts:
        if not t:
            continue
        s = str(t)
        if "42902" in s or "42901" in s:
            return True
        if "重复请求" in s or "重复请求过于频繁" in s or "频繁" in s and "请求" in s:
            return True
    return False


_RATE_LIMIT_HINT = (
    "柠檬云接口限流（42902 重复请求过于频繁），这不是开票失败。"
    "请等 60 秒后再操作，不要立刻重试；重试期间同一发票内容会命中 5 分钟防重复机制。"
)


def _find_browser() -> str:
    """找一个可用的 Chromium 系浏览器做 HTML→PDF。"""
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(p).exists():
            return p
    return ""


def _html_to_pdf(html_path: str) -> str:
    """把发票预览 HTML 转成 PDF，返回 PDF 路径；失败返回空字符串。

    客户在微信里收到 HTML 文件往往点不开或排版错乱，
    转成 PDF 后和正式发票文件形态一致，体验最好。

    坑：预览 HTML 里 #invoice-app 是固定 width: 1050px，加 body padding 32px
    总宽约 1114px，而 A4 纸只有约 794px 可用宽度，直接打印会左右裁切
    （表现为「购买方」「税率」「税额」等内容出画布）。
    解决：注入 @page A4 + html { zoom: 0.68 } 整体缩放，
    1114 × 0.68 ≈ 758px，正好放进 210mm 纸宽（留 5mm 边距）。
    """
    if not html_path or not Path(html_path).is_file():
        return ""
    browser = _find_browser()
    if not browser:
        return ""

    src = Path(html_path)
    out = src.with_suffix(".pdf")
    if out.exists() and out.stat().st_size > 0 and out.stat().st_mtime >= src.stat().st_mtime:
        return str(out)  # 已转换过且不过期

    try:
        raw = src.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""

    marker = "/* invoice-pdf-fit */"
    if marker not in raw:
        css = (
            f"\n    <style>{marker}\n"
            "      @page { size: A4 portrait; margin: 5mm; }\n"
            "      html { zoom: 0.68; }\n"
            "      @media print {\n"
            "        body { padding: 0 !important; background: #fff !important; }\n"
            "        .page-wrapper { box-shadow: none !important; margin-bottom: 10px !important; }\n"
            "      }\n"
            "    </style>\n"
        )
        raw = raw.replace("</head>", css + "  </head>", 1) if "</head>" in raw else css + raw

    # 临时文件放同目录，避免 HTML 里的相对路径失效
    tmp = src.with_name(src.stem + ".pdftmp.html")
    try:
        tmp.write_text(raw, encoding="utf-8")
    except Exception:
        return ""

    try:
        cmd = [
            browser,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--no-pdf-header-footer",
            f"--print-to-pdf={out}",
            tmp.as_uri(),
        ]
        subprocess.run(cmd, capture_output=True, timeout=90)
        # headless 打印是异步的，等文件落地
        for _ in range(30):
            if out.exists() and out.stat().st_size > 0:
                return str(out)
            time.sleep(0.3)
        return ""
    except Exception:
        return ""
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def _read_json_file(path: str):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def _fetch_sellers(force: bool = False):
    """取绑定企业列表，带缓存。

    返回 (items, note)。note 为空表示正常；
    非空表示用了缓存或遇到限流，调用方应据此提示用户。
    """
    now = time.time()
    fresh = _SELLERS_CACHE["items"] and (now - _SELLERS_CACHE["ts"] < _CACHE_TTL)
    if fresh and not force:
        return _SELLERS_CACHE["items"], "cache"

    c = _cfg()
    code, out, errout = _run(["task-preflight-check", "--api-key", c["api_key"]], timeout=180)
    j = _stdout_json(out)
    bc = (j or {}).get("binding_check", {}) or {}
    items = bc.get("enterprise_list") or []
    msg = (bc.get("response_message") or "").strip()

    if items:
        _SELLERS_CACHE.update(ts=now, items=items)
        return items, "cache" if fresh else ""

    limited = ("频繁" in msg) or ("限流" in msg) or ("过于" in msg)
    if _SELLERS_CACHE["items"]:
        return _SELLERS_CACHE["items"], ("rate_limited_use_cache" if limited else "stale_cache")
    if limited:
        return [], "rate_limited"
    return [], msg or (errout[:200] if errout else "未返回企业列表")


# ---------------------------------------------------------------- 工具

_USCC_CHARS = "0123456789ABCDEFGHJKLMNPQRTUWXY"
_USCC_W = [1, 3, 9, 27, 19, 26, 16, 17, 20, 29, 25, 13, 8, 24, 10, 30, 28]


@mcp.tool()
def lemon_check_tax_no(tax_no: str) -> dict:
    """校验 18 位统一社会信用代码（发票抬头税号）的合法性，含 GB 32100 校验位。

    销售方和购买方税号在开票前都应先过一遍。校验不通过就不要继续开票。

    Args:
        tax_no: 18 位统一社会信用代码。
    """
    s = (tax_no or "").strip().upper()
    if len(s) != 18:
        return {"valid": False, "tax_no": s, "message": f"长度应为 18 位，实际 {len(s)} 位"}
    for ch in s:
        if ch not in _USCC_CHARS:
            return {"valid": False, "tax_no": s,
                    "message": f"含非法字符 {ch!r}（I/O/S/V/Z 不在字符集内）"}
    total = sum(_USCC_CHARS.index(s[i]) * _USCC_W[i] for i in range(17))
    expect = (31 - total % 31) % 31
    if _USCC_CHARS.index(s[17]) != expect:
        return {"valid": False, "tax_no": s,
                "message": f"校验位不匹配：期望 {_USCC_CHARS[expect]}，实际 {s[17]}"}
    return {"valid": True, "tax_no": s, "message": "ok"}


@mcp.tool()
def lemon_quote(amount_incl_tax: str, tax_rate: str) -> dict:
    """【强制】按含税总金额和税率试算不含税金额与税额。任何金额计算都必须调用本工具。

    ⚠️ 强制规则：
    1. 用户问税额、价税合计、含税/不含税换算时，必须先调用本工具。
    2. 禁止心算，禁止输出「计算：1000 × 1% = 10」这类自行运算过程。
    3. 本工具返回的数字是唯一权威值，回显给用户时必须原样使用。

    注意：开票时传给 lemon_draft_invoice 的仍然是「含税总额」，
    本工具只用于向用户展示拆分明细。

    Args:
        amount_incl_tax: 含税总金额（元），字符串，如 "101.00"。
        tax_rate: 税率，如 "1%"、"3%"、"6%"、"9%"、"13%"，也接受 "0.01" 这种小数写法。
    """
    from decimal import Decimal, ROUND_HALF_UP

    try:
        gross = Decimal(str(amount_incl_tax).strip())
    except Exception as e:
        return {"ok": False, "error": f"含税金额无法解析：{e}"}

    raw = str(tax_rate).strip()
    try:
        rate = Decimal(raw[:-1]) / 100 if raw.endswith("%") else Decimal(raw)
    except Exception as e:
        return {"ok": False, "error": f"税率无法解析：{e}"}

    if not (Decimal("0") <= rate < Decimal("1")):
        return {"ok": False, "error": f"税率应在 [0,1) 区间，收到 {tax_rate}"}
    if gross <= 0:
        return {"ok": False, "error": "含税金额必须大于 0"}

    # 不含税 = 含税 / (1+税率)，税额 = 含税 - 不含税（保证两者相加等于含税，不差一分）
    net = (gross / (Decimal("1") + rate)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    tax = (gross - net).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return {
        "ok": True,
        "amount_incl_tax": f"{gross.quantize(Decimal('0.01'))}",
        "amount_ex_tax": f"{net}",
        "tax_rate": raw,
        "tax_amount": f"{tax}",
        "check_sum": f"{(net + tax).quantize(Decimal('0.01'))}",
    }


@mcp.tool()
def lemon_health() -> dict:
    """检查柠檬云开票 CLI 的本地环境是否就绪。排查问题时先调这个。"""
    err = _launcher_ok()
    if err:
        return {"ok": False, "error": err}
    items, note = _fetch_sellers()
    if not items and note in ("rate_limited",):
        return {"ok": False, "error": "柠檬云接口限流（重复请求过于频繁），请等 1-2 分钟后再试", "note": note}
    return {
        "ok": True,
        "bound_enterprise_count": len(items),
        "needs_seller_selection": len(items) > 1,
        "note": note,
        "hint": "多个企业时，开票必须先问用户用哪家，再调 lemon_draft_invoice",
    }


@mcp.tool()
def lemon_list_sellers(query: str = "", limit: int = 20, refresh: bool = False) -> dict:
    """列出当前 API Key 绑定的开票企业（销售方候选），可按名称或税号过滤。

    开票前如果不知道用哪家企业，先用本工具查，再用返回的 uscc 传给 lemon_draft_invoice。
    结果有 5 分钟缓存，避免触发柠檬云的频率限制。

    Args:
        query: 过滤关键词，企业名称片段或税号片段，空字符串表示不过滤。
        limit: 最多返回多少条，默认 20，最大 50。
        refresh: 是否强制刷新缓存，默认 false。
    """
    items, note = _fetch_sellers(force=bool(refresh))
    if note == "rate_limited":
        return {"ok": False, "error": "柠檬云接口限流（重复请求过于频繁），请等 1-2 分钟后再试"}

    total = len(items)
    q = (query or "").strip().lower()
    if q:
        items = [x for x in items if q in (x.get("enterpriseName") or "").lower()
                 or q in (x.get("uscc") or "").lower()]

    limit = max(1, min(int(limit or 20), 50))
    shown = items[:limit]
    rows = [{
        "enterprise_name": x.get("enterpriseName"),
        "uscc": x.get("uscc"),
        "area_code": x.get("areaCode"),
        "taxpayer_type": "小规模纳税人" if x.get("nsrzg") == 1 else "一般纳税人",
        "tax_module_enabled": x.get("taxModuleEnabled"),
    } for x in shown]

    res = {
        "ok": True,
        "total_bound": total,
        "matched": len(items),
        "returned": len(rows),
        "sellers": rows,
        "from_cache": note in ("cache", "rate_limited_use_cache", "stale_cache"),
    }
    if note == "rate_limited_use_cache":
        res["note"] = "柠檬云接口限流中，本次展示的是缓存结果"
    if len(items) > limit:
        res["hint"] = f"还有 {len(items) - limit} 条未显示，请用 query 缩小范围（传企业名或税号片段）"
    if not items:
        res["hint"] = "没有匹配的企业，检查 API Key 是否绑定了该企业，或换个关键词"
    return res


@mcp.tool()
def lemon_search_buyer(query: str) -> dict:
    """按企业名称或税号搜索购买方，用于补全购方信息（尤其是购方税号）。

    客户只给了公司名、没给税号时，先用本工具搜索；有多个候选要让用户选，不能默认取第一个。

    Args:
        query: 购买方企业名称或统一社会信用代码片段。
    """
    c = _cfg()
    code, out, errout = _run(["issue-search-enterprise", "--query", query, "--api-key", c["api_key"]], timeout=180)
    j = _stdout_json(out)
    if j is None:
        return {"ok": False, "exit": code, "error": "未返回 JSON", "stdout": out[:800], "stderr": errout[:600]}
    j["ok"] = True
    return j


@mcp.tool()
def lemon_draft_invoice(
    seller_uscc: str,
    buyer_name: str,
    amount_incl_tax: str,
    item_name: str,
    tax_rate: str = "1%",
    buyer_tax_no: str = "",
    buyer_is_person: bool = False,
    invoice_type: str = "普通发票",
    remark: str = "",
    quantity: str = "",
    unit: str = "",
    price_incl_tax: str = "",
) -> dict:
    """开票第一阶段：生成发票预览（不会真正开票）。

    必须先调用本工具生成预览，把 preview_markdown 原样展示给用户并等待确认；
    用户明确回复「确认开票」后，才能调用 lemon_confirm_invoice(task_file)。

    Args:
        seller_uscc: 销售方统一社会信用代码，必填，从不猜测，必须由用户明确给出。
        buyer_name: 购买方名称，必填。
        amount_incl_tax: 含税总金额（元），字符串，如 "101.00"。
        item_name: 项目名称，如 "技术服务费"。
        tax_rate: 税率，如 "1%"、"3%"、"6%"、"13%"。小规模纳税人通常为 1% 或 3%。
        buyer_tax_no: 购买方统一社会信用代码，企业购方必填；自然人留空。
        buyer_is_person: 购买方是否为自然人。
        invoice_type: "普通发票" 或 "增值税专用发票"。
        remark: 备注，可空。
        quantity: 数量，可空。
        unit: 单位，可空。
        price_incl_tax: 含税单价，可空；填了 quantity 建议同时填本项。
    """
    err = _launcher_ok()
    if err:
        return {"ok": False, "error": err}
    if not (seller_uscc or "").strip():
        return {"ok": False, "error": "销售方税号 seller_uscc 不能为空，必须先向用户确认用哪家企业开票"}
    if not (buyer_name or "").strip():
        return {"ok": False, "error": "购买方名称 buyer_name 不能为空"}
    if not buyer_is_person and not (buyer_tax_no or "").strip() and invoice_type == "增值税专用发票":
        return {"ok": False, "error": "开具增值税专用发票必须提供购买方税号 buyer_tax_no"}
    if not (tax_rate or "").strip():
        return {"ok": False,
                "error": "税率 tax_rate 不能为空。小规模纳税人通常 1% 或 3%；一般纳税人 6%/9%/13%。"
                         "不确定就先问用户，不要留空提交。"}

    detail = {
        "projectName": item_name,
        "taxInclusiveAmount": str(amount_incl_tax),
        "taxRate": tax_rate,
    }
    if quantity:
        detail["quantity"] = str(quantity)
    if unit:
        detail["unit"] = unit
    if price_incl_tax:
        detail["taxInclusivePrice"] = str(price_incl_tax)

    purchaser = {"isNaturePerson": bool(buyer_is_person), "name": buyer_name}
    if (buyer_tax_no or "").strip():
        purchaser["uscc"] = buyer_tax_no.strip()

    payload = {
        "uscc": seller_uscc.strip(),
        "invoices": [{
            "invoiceType": invoice_type,
            "purchaserInfo": purchaser,
            "details": [detail],
        }],
    }
    if remark:
        payload["invoices"][0]["remark"] = remark

    c = _cfg()
    ws = Path(c["workspace"])
    ws.mkdir(parents=True, exist_ok=True)
    inp = ws / f"draft-input-{int(__import__('time').time())}.json"
    inp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    code, out, errout = _run(["issue-batch-invoice-info-check", "--input", str(inp), "--pretty",
                              "--api-key", c["api_key"]], timeout=300)
    if _is_rate_limited(out, errout):
        return {"ok": False, "rate_limited": True, "error": _RATE_LIMIT_HINT,
                "exit": code, "stdout": out[:400]}
    task_file = _extract_task_path(out)
    task = _read_json_file(task_file) if task_file else None

    check = (task or {}).get("check_result", {}) or {}
    preview_md = check.get("invoice_preview_markdown", "") or ""
    preview_html = check.get("invoice_preview_path", "") or ""

    passed = bool(check.get("validation_passed"))

    # 把预览 HTML 转成 PDF，方便作为文件发给客户
    preview_pdf = ""
    if preview_html:
        try:
            preview_pdf = _html_to_pdf(preview_html)
        except Exception:
            preview_pdf = ""

    result = {
        "ok": passed,
        "validation_passed": passed,
        "validation_errors": check.get("validation_errors", []) or [],
        "missing_fields_by_module": check.get("missing_fields_by_module", {}) or {},
        "task_status": (task or {}).get("task_status", ""),
        "task_file": task_file,
        "preview_markdown": preview_md,
        "preview_html_path": preview_html,
        "preview_pdf_path": preview_pdf,
        "exit": code,
    }
    if not passed:
        result["hint"] = "检查未通过，按 validation_errors 修正后重新调用本工具；不要尝试确认开票"
        if errout:
            result["stderr"] = errout[:800]
    else:
        result["next"] = (
            "① 把 preview_markdown 原样展示给用户（⛔ 不要贴 preview_html_path 本地路径）。"
            "② 若 preview_pdf_path 非空，调用 send_invoice_file("
            "file_path=preview_pdf_path, caption='发票预览，请核对') 把票样作为文件发给客户。"
            "③ 等用户明确回复「确认开票」，再调用 lemon_confirm_invoice(task_file=上面返回的 task_file)。"
        )
    return result


def _download_invoice_files(task_file: str, task: dict) -> list:
    """把开票结果里的 PDF/OFD 立刻下载到本地，返回已落地文件列表。

    柠檬云返回的是 OSS 预签名链接，约 1 小时后失效，必须立刻落地。
    """
    import urllib.request

    ir = task.get("issue_result", {}) or {}
    data = (ir.get("issue_status_response") or {}).get("data") or {}
    lst = data.get("list") or [] if isinstance(data, dict) else []

    c = _cfg()
    outdir = Path(c["workspace"]) / "invoice-files" / time.strftime("%Y-%m")
    outdir.mkdir(parents=True, exist_ok=True)

    saved = []
    for item in lst:
        d = item.get("data") or {}
        f = item.get("file") or {}
        fphm = d.get("sdphm") or d.get("fphm") or ""
        if not fphm:
            continue
        for kind in ("pdf", "ofd"):
            url = f.get(kind)
            if not url:
                continue
            dest = outdir / f"{fphm}.{kind}"
            if dest.exists() and dest.stat().st_size > 0:
                saved.append({"kind": kind, "path": str(dest), "size": dest.stat().st_size,
                              "invoice_no": fphm, "cached": True})
                continue
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=90) as r:
                    blob = r.read()
                dest.write_bytes(blob)
                saved.append({"kind": kind, "path": str(dest), "size": len(blob),
                              "invoice_no": fphm, "cached": False})
            except Exception as e:
                saved.append({"kind": kind, "path": "", "invoice_no": fphm,
                              "error": f"{type(e).__name__}: {e}"})
    return saved


@mcp.tool()
def lemon_confirm_invoice(task_file: str) -> dict:
    """开票第二阶段：凭已确认的预览正式开票。

    只允许在用户明确回复「确认开票」之后调用。
    task_file 必须来自 lemon_draft_invoice 的返回，不能自己拼。

    如果失败原因是「税局登录失效」，会自动对该企业做一次实名重登，
    成功后自动重试开票，无需用户介入。重登通常耗时 20-180 秒。

    Args:
        task_file: lemon_draft_invoice 返回的 task_file 绝对路径。
    """
    return _confirm_impl(task_file, allow_relogin=True)


def _needs_relogin(task_status: str, ir: dict, out: str, errout: str) -> bool:
    """判断失败是否属于「税局登录失效」，需要重登。"""
    blob = " ".join([
        str(task_status or ""),
        str((ir or {}).get("error_message") or ""),
        str(out or "")[:2000],
        str(errout or "")[:1000],
    ]).lower()
    keys = (
        "login_required",
        "login readiness failed",
        "quick_login",
        "登录已过期",
        "登录失效",
        "未发起登录任务",
        "登录状态未知",
        "需要登录",
    )
    return any(k.lower() in blob for k in keys)


def _confirm_impl(task_file: str, allow_relogin: bool = True) -> dict:
    err = _launcher_ok()
    if err:
        return {"ok": False, "error": err}
    if not task_file or not Path(task_file).exists():
        return {"ok": False, "error": f"task_file 不存在：{task_file}"}

    before = _read_json_file(task_file) or {}
    if not (before.get("check_result", {}) or {}).get("validation_passed"):
        return {"ok": False, "error": "该任务未通过校验，不能确认开票，请重新 draft"}

    # 只有「真的开出了票」才拒绝重复提交；
    # 登录过期、防重复拦截、预览未确认这类失败，允许复用原任务重试。
    ir0 = before.get("issue_result") or {}
    done = bool((ir0.get("issue_status_result") or {}).get("completed")) or bool(ir0.get("issue_completed"))
    has_invoice = bool(((ir0.get("issue_status_response") or {}).get("data") or {}).get("list")) if isinstance(
        (ir0.get("issue_status_response") or {}).get("data"), dict) else False
    if done or has_invoice:
        return {"ok": False,
                "error": "该任务已成功开票，禁止重复提交；如需查结果用 lemon_task_result",
                "task_file": task_file}
    failed_before = bool(ir0.get("issue_failed"))

    c = _cfg()
    code, out, errout = _run(["issue-from-output", "--task-file", task_file,
                              "--confirm-preview", "--pretty", "--api-key", c["api_key"]], timeout=420)
    after = _read_json_file(task_file) or {}
    ir = after.get("issue_result", {}) or {}
    st = ir.get("issue_status_response", {}) or {}
    completed = (ir.get("issue_status_result", {}) or {}).get("completed")

    if _is_rate_limited(out, errout, json.dumps(st, ensure_ascii=False) if st else ""):
        return {
            "ok": False, "rate_limited": True, "submitted": False,
            "error": _RATE_LIMIT_HINT,
            "task_status": after.get("task_status", ""),
            "task_file": task_file,
            "hint": "等 60 秒后用 lemon_task_result 查这个 task_file 的真实状态，再决定是否重试",
        }

    # ---- 登录失效 → 自动重登 → 重试一次 ----
    if allow_relogin and _needs_relogin(after.get("task_status", ""), ir, out, errout):
        seller_uscc = str(((before.get("raw_input_json") or {}).get("uscc")) or "").strip()
        relogin_info = {"seller_uscc": seller_uscc, "attempted": False}

        if seller_uscc:
            try:
                from relogin_bridge import relogin_for_seller  # 同目录

                relogin_info["attempted"] = True
                r = relogin_for_seller(seller_uscc, timeout=420)
                relogin_info.update({
                    "ok": bool(r.get("ok")),
                    "message": r.get("message", ""),
                    "elapsed": r.get("elapsed", 0.0),
                    "status": r.get("status", ""),
                })
            except Exception as exc:
                relogin_info["ok"] = False
                relogin_info["message"] = f"重登模块异常：{type(exc).__name__}: {exc}"

            if relogin_info.get("ok"):
                # 重登成功 → 复用同一任务再提交一次（不再允许二次重登，防死循环）
                retry = _confirm_impl(task_file, allow_relogin=False)
                retry["relogin"] = relogin_info
                retry["retried_after_relogin"] = True
                return retry

        return {
            "ok": False,
            "submitted": False,
            "need_relogin": True,
            "task_status": after.get("task_status", ""),
            "task_file": task_file,
            "error": "电子税局登录失效，自动重登未成功",
            "relogin": relogin_info,
            "hint": (
                "告诉用户：该企业的税局登录需要人工重新验证。"
                "同时检查接码设备（Air724UG）是否在线、手机卡是否有信号。"
            ),
        }

    # 开票成功 → 立刻把 PDF/OFD 下载到本地（OSS 链接约 1 小时失效）
    files = []
    if completed or (st.get("data") or {}).get("status") == 1:
        try:
            files = _download_invoice_files(task_file, after)
        except Exception as e:
            files = [{"error": f"下载失败：{type(e).__name__}: {e}"}]

    return {
        "ok": True,
        "submitted": True,
        "retried": failed_before,
        "exit": code,
        "task_status": after.get("task_status", ""),
        "completed": completed,
        "result_code": st.get("code"),
        "result_status": (st.get("data") or {}).get("status"),
        "result_list": (st.get("data") or {}).get("list", []) if isinstance(st.get("data"), dict) else [],
        "invoice_files": files,
        "report_markdown": ir.get("issue_result_markdown", "") or "",
        "report_path": ir.get("issue_result_markdown_path", "") or "",
        "stdout": out[:1500],
        "stderr": errout[:600],
        "hint": ("开票成功后，invoice_files 里是已下载到本地的 PDF/OFD 绝对路径。"
                 "把摘要（发票号、购方、金额）告诉用户，并把 PDF 文件发给他。"
                 "⛔ 绝对不要把任何本地文件路径（E:\\...）或本地 HTML 链接发给用户，客户打不开。"
                 "尚未取得终态时不要重复提交，用 lemon_task_result 查询。"),
    }


@mcp.tool()
def lemon_task_result(task_file: str) -> dict:
    """查询已有开票任务的状态/结果（纯本地读取，不会提交、不会改变任务状态）。

    ⚠️ 本工具只读 task 文件，不调用官方 CLI。
    因为 issue-from-output 是「提交或查询」共用的命令，缺 --confirm-preview 时
    会被当成一次失败的提交，把任务标记成 issue_failed，进而触发 5 分钟防重复。

    Args:
        task_file: 任务文件绝对路径。
    """
    if not task_file or not Path(task_file).exists():
        return {"ok": False, "error": f"task_file 不存在：{task_file}"}
    j = _read_json_file(task_file) or {}
    cr = j.get("check_result", {}) or {}
    ir = j.get("issue_result", {}) or {}
    st = ir.get("issue_status_response", {}) or {}
    data = st.get("data") or {}

    rows = []
    for item in (data.get("list") or []) if isinstance(data, dict) else []:
        rows.append({
            "fphm": item.get("fphm") or item.get("invoiceNo"),
            "resultCode": item.get("resultCode"),
            "reason": item.get("reason"),
            "jshj": item.get("jshj"),
        })

    return {
        "ok": True,
        "source": "local_task_file",
        "task_status": j.get("task_status", ""),
        "created_at": j.get("created_at", ""),
        "validation_passed": cr.get("validation_passed"),
        "preview_confirmed": cr.get("invoice_preview_confirmed"),
        "submitted": bool(ir),
        "completed": (ir.get("issue_status_result", {}) or {}).get("completed"),
        "issue_failed": ir.get("issue_failed"),
        "error_message": ir.get("error_message", ""),
        "duplicate_guard": ir.get("duplicate_guard"),
        "result_code": st.get("code"),
        "result_status": data.get("status") if isinstance(data, dict) else None,
        "invoices": rows,
        "report_markdown": ir.get("issue_result_markdown", "") or "",
        "report_path": ir.get("issue_result_markdown_path", "") or "",
    }


@mcp.tool()
def lemon_auth(task_file: str, action: str = "start") -> dict:
    """开票权限认证：生成二维码（start）或校验扫码状态（verify）。

    当开票结果提示需要实名/人脸/扫码认证时使用。

    Args:
        task_file: 当前任务的 task_file 绝对路径。
        action: "start" 生成二维码；"verify" 校验用户扫码后的状态。
    """
    err = _launcher_ok()
    if err:
        return {"ok": False, "error": err}
    if action not in ("start", "verify"):
        return {"ok": False, "error": "action 只能是 start 或 verify"}
    if not task_file or not Path(task_file).exists():
        return {"ok": False, "error": f"task_file 不存在：{task_file}"}
    c = _cfg()
    code, out, errout = _run(["issue-auth-workflow", "--task-file", task_file,
                              "--action", action, "--pretty", "--api-key", c["api_key"]], timeout=240)
    after = _read_json_file(task_file) or {}
    ar = after.get("issue_auth_result", {}) or {}
    return {
        "ok": True,
        "action": action,
        "qrcode_image_paths": ar.get("qrcode_image_paths", []),
        "qrcode_markdown_path": ar.get("qrcode_markdown_path", ""),
        "auth_passed": ar.get("auth_passed"),
        "verify_markdown": ar.get("verify_markdown", "") or "",
        "stdout": out[:1200],
        "stderr": errout[:600],
        "hint": ("把二维码图片路径发给用户扫码（5 分钟内有效，国家网络身份认证APP 或 电子税局APP）；"
                 "用户扫码后调用 action=verify"),
    }


def _iter_tasks():
    """遍历工作区里所有开票任务，产出规范化记录。"""
    c = _cfg()
    tasks_dir = Path(c["workspace"]) / "invoice-issue" / "tasks"
    if not tasks_dir.exists():
        return
    for f in sorted(tasks_dir.glob("*.json"), reverse=True):
        if f.name == "current-task-path.json":
            continue
        j = _read_json_file(str(f))
        if not j:
            continue
        ri = j.get("raw_input_json") or {}
        seller_uscc = ri.get("uscc") or ""
        seller_name = ((j.get("enterprise_context") or {}).get("enterpriseName") or "")

        # 从开票结果里取发票号，用于按票号检索
        invoice_nos = []
        try:
            ir = j.get("issue_result") or {}
            data = (ir.get("issue_status_response") or {}).get("data") or {}
            for item in (data.get("list") or []) if isinstance(data, dict) else []:
                d = item.get("data") or {}
                no = d.get("sdphm") or d.get("fphm")
                if no and str(no) != "0":
                    invoice_nos.append(str(no))
        except Exception:
            pass
        for inv in (ri.get("invoices") or []):
            p = inv.get("purchaserInfo") or {}
            details = inv.get("details") or []
            total = 0.0
            items = []
            rates = []
            for d in details:
                try:
                    total += float(d.get("taxInclusiveAmount") or 0)
                except Exception:
                    pass
                if d.get("projectName"):
                    items.append(d["projectName"])
                if d.get("taxRate"):
                    rates.append(str(d["taxRate"]))
            yield {
                "task_file": str(f),
                "created_at": j.get("created_at", ""),
                "task_status": j.get("task_status", ""),
                "seller_name": seller_name,
                "seller_uscc": seller_uscc,
                "buyer_name": p.get("name") or "",
                "buyer_uscc": p.get("uscc") or "",
                "buyer_is_person": bool(p.get("isNaturePerson")),
                "invoice_type": inv.get("invoiceType", ""),
                "invoice_nos": invoice_nos,
                "total_incl_tax": round(total, 2),
                "items": items,
                "tax_rates": rates,
                "submitted": bool(j.get("issue_result")),
            }


@mcp.tool()
def lemon_history(query: str = "", limit: int = 20) -> dict:
    """查询历史开票记录（含未提交的草稿），可按购方名称、税号或销售方过滤。

    用于回答「这个客户以前开过什么票」「上周开了哪些票」。

    Args:
        query: 过滤关键词，匹配购方名称/税号/销售方名称，空字符表示全部。
        limit: 最多返回条数，默认 20，最大 100。
    """
    q = (query or "").strip().lower()
    rows = []
    for r in _iter_tasks():
        if q:
            blob = "|".join([
                str(r["buyer_name"]), str(r["buyer_uscc"]),
                str(r["seller_name"]), str(r["seller_uscc"]),
                " ".join(r.get("invoice_nos") or []),
            ]).lower()
            if q not in blob:
                continue
        rows.append(r)
        if len(rows) >= max(1, min(int(limit or 20), 100)):
            break
    return {"ok": True, "count": len(rows), "records": rows}


@mcp.tool()
def lemon_customer_profile(query: str) -> dict:
    """客户画像：按购方名称或税号汇总历史开票习惯。

    返回开票次数、累计金额、常开项目、常用税率、最近一次时间和常用销售方。
    用于回答「这个客户的习惯是什么」「他一般开多少钱」。

    Args:
        query: 购方名称或税号片段。
    """
    q = (query or "").strip().lower()
    if not q:
        return {"ok": False, "error": "请提供客户名称或税号"}

    hits = []
    for r in _iter_tasks():
        blob = f"{r['buyer_name']}|{r['buyer_uscc']}".lower()
        if q in blob:
            hits.append(r)
    if not hits:
        return {"ok": True, "found": False, "query": query,
                "hint": "该客户暂无开票记录"}

    from collections import Counter
    total = sum(r["total_incl_tax"] for r in hits)
    items = Counter()
    rates = Counter()
    sellers = Counter()
    for r in hits:
        for it in r["items"]:
            items[it] += 1
        for rt in r["tax_rates"]:
            rates[rt] += 1
        if r["seller_name"]:
            sellers[r["seller_name"]] += 1

    return {
        "ok": True,
        "found": True,
        "buyer_name": hits[0]["buyer_name"],
        "buyer_uscc": hits[0]["buyer_uscc"],
        "invoice_count": len(hits),
        "total_incl_tax": round(total, 2),
        "avg_incl_tax": round(total / len(hits), 2),
        "top_items": items.most_common(3),
        "top_tax_rates": rates.most_common(3),
        "top_sellers": sellers.most_common(3),
        "last_created_at": hits[0]["created_at"],
        "submitted_count": sum(1 for r in hits if r["submitted"]),
        "draft_count": sum(1 for r in hits if not r["submitted"]),
    }


if __name__ == "__main__":
    mcp.run()
