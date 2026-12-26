"""验证码接收器 —— 监听 8001，接收接码设备发来的短信。

数据来源：Air724UG 短信转发模块 → 花生壳 → 本机 8001
推送格式：POST /webhook/sms  {"title":"SMS","desp":"<短信原文>"}

接口：
    GET  /                  查看最近记录（网页）
    GET  /raw               原始 JSONL
    GET  /latest            最新一条短信 + 提取出的验证码
    GET  /latest?since=15:30:00   只取该时间之后的
    GET  /code              只返回验证码字符串，取不到返回空
    POST /任何路径           接收设备推送

验证码提取优先级：
    ① 「验证码是：123456」这类带上下文的 → 最可靠
    ② 「动态码/校验码/code」附近的数字
    ③ 兜底：正文里的 4-8 位独立数字（排除年份、发件号码）
"""

from __future__ import annotations

import base64
import datetime
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "0.0.0.0"
PORT = 8001

BASE = Path(__file__).resolve().parent
LOG_FILE = BASE / "received.jsonl"
FILE_DIR = BASE / "files"
FILE_DIR.mkdir(exist_ok=True)

_LOCK = threading.Lock()

# 只保留最近这么多条，避免日志无限增长
MAX_KEEP = 2000

# ---- 验证码提取规则，按可靠性排序 ----
_CODE_PATTERNS = [
    r"(?:验证码|校验码|动态码|动态密码|确认码|安全码|授权码)[是为]?[:：\s]*([0-9]{4,8})",
    r"(?i)\bcode[:\s]*([0-9]{4,8})",
]
# 明显不是验证码的数字：年份、发件号码、时间
_NOISE_PATTERNS = [
    r"发件号码[:：\s]*\d+",
    r"发件时间[:：\s]*[\d\-\s:]+",
    r"ICCID[:：\s]*[0-9A-Fa-f]+",
    r"信号[:：\s]*[-\d]+dBm",
    r"温度[:：\s]*[\d.]+",
    r"开机时长[:：\s]*[\d:]+",
    r"\b(19|20)\d{2}\b",          # 年份
]


def extract_code(text: str) -> tuple[str, str]:
    """从短信原文里提取验证码。返回 (code, 命中规则说明)。"""
    if not text:
        return "", ""

    # ① 带上下文优先
    for pat in _CODE_PATTERNS:
        m = re.search(pat, text)
        if m:
            return m.group(1), "context"

    # ② 去掉噪音后再兜底
    cleaned = text
    for pat in _NOISE_PATTERNS:
        cleaned = re.sub(pat, " ", cleaned)

    candidates = re.findall(r"\b\d{4,8}\b", cleaned)
    if candidates:
        # 6 位最像验证码，其次是 4/5/8 位
        candidates.sort(key=lambda x: (abs(len(x) - 6), -len(x)))
        return candidates[0], "fallback"

    return "", "none"


def _try_decode(raw: bytes) -> dict:
    out = {"bytes": len(raw)}
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            out["text"] = raw.decode(enc)
            out["encoding"] = enc
            break
        except Exception:
            continue
    else:
        out["encoding"] = "binary"
        out["text"] = base64.b64encode(raw).decode("ascii")

    text = out.get("text") or ""

    # 解析 JSON（设备的 custom_post 格式）
    if text.strip()[:1] in "[{":
        try:
            out["json"] = json.loads(text)
        except Exception:
            pass

    # 从 JSON 的 desp/content 字段或原文里提取
    payload_text = text
    if out.get("json"):
        j = out["json"]
        for key in ("desp", "content", "msg", "message", "text"):
            if isinstance(j, dict) and isinstance(j.get(key), str):
                payload_text = j[key]
                break

    code, how = extract_code(payload_text)
    if code:
        out["code"] = code
        out["code_rule"] = how
        out["payload_text"] = payload_text

    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "CodeReceiver/2.0"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return self._page()
        if p == "/raw":
            return self._raw()
        if p == "/latest":
            return self._latest()
        if p == "/code":
            return self._code_only()
        if p == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        return self._capture()

    def do_POST(self):
        return self._capture()

    def do_PUT(self):
        return self._capture()

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    # ---------- 记录 ----------
    def _capture(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""

        record = {
            "time": datetime.datetime.now().isoformat(timespec="seconds"),
            "method": self.command,
            "path": self.path,
            "client": self.client_address[0],
            "host": self.headers.get("Host", ""),
            "headers": {k: v for k, v in self.headers.items()},
            "body": _try_decode(raw),
        }

        if raw and record["body"].get("encoding") == "binary":
            fname = f"{datetime.datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.bin"
            (FILE_DIR / fname).write_bytes(raw)
            record["body"]["saved_file"] = fname

        with _LOCK:
            with LOG_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._trim()

        body = record["body"]
        print("=" * 70)
        print(
            f"[{record['time']}] {record['method']} {record['path']} "
            f"host={record['host']} body={body['bytes']}B enc={body['encoding']}"
        )
        if body.get("code"):
            print(f"  🔑 验证码 = {body['code']}  ({body.get('code_rule')})")
        if body.get("payload_text"):
            one_line = body["payload_text"].replace("\n", " | ")[:200]
            print(f"  正文: {one_line}")
        sys.stdout.flush()

        self._json({"code": 0, "msg": "ok"})

    def _trim(self):
        try:
            lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) > MAX_KEEP:
                LOG_FILE.write_text(
                    "\n".join(lines[-MAX_KEEP:]) + "\n", encoding="utf-8"
                )
        except Exception:
            pass

    # ---------- 查询 ----------
    def _records(self) -> list[dict]:
        out = []
        if not LOG_FILE.exists():
            return out
        for line in LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            # 兼容旧版日志：早期记录只有 candidate_codes，没有 code，
            # 这里用当前规则重新提取一次，避免历史数据取不到码。
            body = rec.get("body") or {}
            if not body.get("code"):
                payload = (
                    body.get("payload_text")
                    or (body.get("json") or {}).get("desp")
                    or (body.get("json") or {}).get("content")
                    or body.get("text")
                    or ""
                )
                code, how = extract_code(payload)
                if code:
                    body["code"] = code
                    body["code_rule"] = how
                    body["payload_text"] = payload
            out.append(rec)
        return out

    def _latest(self):
        since = ""
        if "?" in self.path:
            from urllib.parse import parse_qs

            q = parse_qs(self.path.split("?", 1)[1])
            since = (q.get("since") or [""])[0]

        # 只认带验证码的记录，倒序找第一条
        for rec in reversed(self._records()):
            body = rec.get("body") or {}
            if not body.get("code"):
                continue
            if since and rec.get("time", "") < since:
                break
            self._json({
                "ok": True,
                "code": body["code"],
                "rule": body.get("code_rule", ""),
                "time": rec.get("time", ""),
                "text": body.get("payload_text", ""),
            })
            return

        self._json({"ok": False, "code": "", "msg": "没有取到验证码"})

    def _code_only(self):
        for rec in reversed(self._records()):
            body = rec.get("body") or {}
            if body.get("code"):
                data = body["code"].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------- 输出 ----------
    def _json(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _raw(self):
        data = LOG_FILE.read_bytes() if LOG_FILE.exists() else b"(empty)"
        self.send_response(200)
        self.send_header("Content-Type", "application/jsonlines; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _page(self):
        rows = []
        recs = self._records()
        for r in recs[-80:]:
            b = r.get("body") or {}
            code = b.get("code") or ""
            text = (b.get("payload_text") or b.get("text") or "")[:260]
            rows.append(
                f"<tr><td>{r.get('time','')}</td>"
                f"<td>{r.get('method','')}</td>"
                f"<td>{r.get('path','')}</td>"
                f"<td class=code>{code}</td>"
                f"<td><pre>{_esc(text)}</pre></td></tr>"
            )

        last = next(
            (r for r in reversed(recs) if (r.get("body") or {}).get("code")), None
        )
        banner = ""
        if last:
            b = last["body"]
            banner = (
                f"<div class=last>最新验证码："
                f"<span class=big>{b['code']}</span>"
                f"<span class=meta>（{last.get('time','')}，规则 {b.get('code_rule','')}）</span></div>"
            )

        html = f"""<!doctype html><meta charset=utf-8>
<title>验证码接收器</title>
<style>
body{{font-family:system-ui,sans-serif;margin:20px;background:#fafafa}}
h2{{margin:0 0 10px;font-size:18px}}
.last{{background:#e8f5e9;border:1px solid #a5d6a7;padding:12px 16px;border-radius:6px;margin-bottom:14px}}
.big{{font-size:26px;font-weight:700;color:#1b5e20;letter-spacing:2px;margin:0 8px}}
.meta{{color:#558b2f;font-size:12px}}
.bar{{margin-bottom:12px;color:#666;font-size:13px}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:13px}}
th,td{{border:1px solid #e0e0e0;padding:6px 8px;text-align:left;vertical-align:top}}
th{{background:#f5f5f5;position:sticky;top:0}}
td.code{{font-weight:700;color:#c62828;font-family:monospace;font-size:15px}}
pre{{margin:0;white-space:pre-wrap;word-break:break-all;color:#333}}
</style>
<h2>验证码接收器 <span style="font-size:12px;color:#888">:8001</span></h2>
{banner}
<div class=bar>
共 {len(recs)} 条 · <a href="/raw">原始日志</a> ·
<a href="/latest">/latest</a> · <a href="/code">/code</a>
</div>
<table>
<tr><th style="width:150px">时间</th><th style="width:60px">方法</th>
<th style="width:130px">路径</th><th style="width:90px">验证码</th><th>内容</th></tr>
{''.join(rows) or '<tr><td colspan=5 style="text-align:center;color:#999;padding:30px">还没有记录</td></tr>'}
</table>"""
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("=" * 70)
    print(f"验证码接收器 v2 已启动")
    print(f"  本机     http://127.0.0.1:{PORT}/")
    print(f"  取最新码 http://127.0.0.1:{PORT}/latest")
    print(f"  只拿码   http://127.0.0.1:{PORT}/code")
    print("  Ctrl+C 停止")
    print("=" * 70)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        srv.server_close()


if __name__ == "__main__":
    main()
