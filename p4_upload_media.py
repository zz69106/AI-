#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P4 uploadMedia 三步移植验证
===========================

背景（很重要，先看懂再跑）：
  官方 Python SDK wecom-aibot-python-sdk 1.0.2 **没有** upload_media；
  官方 Node SDK @wecom/aibot-node-sdk 1.0.7 有 uploadMedia()，实现是
  「init → chunk × N → finish」三步，全部走 WebSocket 帧（cmd 见下），不是 REST。
  本脚本把这三步用 Python 复刻，并验证「上传一个小 PDF → 拿 media_id → 在群里发文件」。

Node 版三步的请求格式（摘自 @wecom/aibot-node-sdk 1.0.7 的源码与类型定义）：

  第 1 步  初始化
    cmd : aibot_upload_media_init
    body: { type, filename, total_size, total_chunks, md5 }
          type        素材类型，'file' | 'image' | 'voice' | 'video'
          filename    文件名
          total_size  文件总字节数
          total_chunks 分片总数 = ceil(total_size / 512KB)
          md5         文件 MD5（十六进制小写，可选项）
    返回: body.upload_id

  第 2 步  分片上传（可并发，脚本里为稳妥改成串行）
    cmd : aibot_upload_media_chunk
    body: { upload_id, chunk_index, base64_data }
          chunk_index 分片序号 —— 类型定义注释写「从 1 开始」，
                      但 Node 实现用的是 0 基（chunkIndex 从 0 开始）。
                      ★ 这一项列为「未确认」，脚本用 --chunk-index-base 可切换实测。
          base64_data 分片内容（Base64 编码前每片 ≤ 512KB）
    返回: errcode=0 即成功

  第 3 步  完成上传
    cmd : aibot_upload_media_finish
    body: { upload_id }
    返回: body.media_id（临时素材 ID，官方注释称 3 天内有效）
          body.type / body.created_at

  拿 media_id 之后发文件：
    被动回复：cmd aibot_respond_msg   body { msgtype: "file", file: { media_id } }
    主动发送：cmd aibot_send_msg      body { chatid, msgtype: "file", file: { media_id } }

本脚本的行为：
  1. 连接（只连测试机器人）→ 上传一个 PDF（默认自动生成一个测试用占位 PDF）
  2. 打印 media_id
  3. 可选：--reply 等一条消息，用 media_id 被动回复文件消息
  4. 可选：--send-to <chatid/userid> 主动发送文件消息
  5. 每一步的请求/响应都落盘到 results/p4_upload_<时间>.json（secret 已打码）

用法：
  python p4_upload_media.py                                  # 只上传，拿 media_id
  python p4_upload_media.py --pdf D:\\test\\small.pdf --reply  # 上传后被动回复文件
  python p4_upload_media.py --pdf small.pdf --send-to wrXXXX   # 主动发到群
  python p4_upload_media.py --chunk-index-base 1 --reply       # 实测 1 基址是否可用
  python p4_upload_media.py --show-spec                        # 只看 Node 三步协议说明
  python p4_upload_media.py --http-draft                       # 看 HTTP 草案与未确认项

未确认项（不要当成结论）：
  U1 chunk_index 基址：0 还是 1（本脚本默认 0，跟 Node 实现一致，可用参数实测）
  U2 md5 是否必填：Node 传了，官方类型标可选；本脚本默认传
  U3 100 分片 / ~50MB 上限是否为硬限制（来自 Node 源码的本地校验，不是服务端返回）
  U4 media_id 有效期「3 天」是否准确（来自类型注释）
  U5 单分片 512KB 是否为服务端上限（来自 Node 源码常量，没有服务端报错证据）
  U6 是否存在 REST 版上传接口（Node SDK 未使用；本脚本的 HTTP 草案只是占位）
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

try:
    from aibot import WSClient, WSClientOptions, generate_req_id
except ImportError:
    print("[错误] 未安装官方 SDK wecom-aibot-python-sdk。")
    print("       请先执行：pip install -r requirements.txt")
    sys.exit(2)


RESULTS_DIR = Path(__file__).resolve().parent / "results"
CHUNK_SIZE = 512 * 1024  # 与 Node SDK 一致：Base64 编码前每片 512KB
MAX_CHUNKS = 100  # Node SDK 本地校验：超过 100 片（约 50MB）直接报错

CMD_INIT = "aibot_upload_media_init"
CMD_CHUNK = "aibot_upload_media_chunk"
CMD_FINISH = "aibot_upload_media_finish"

SENSITIVE_KEYS = {"secret", "token", "access_token", "aeskey", "aes_key", "password"}
SECRET_VALUES: list[str] = []


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def register_secret(value: str) -> None:
    if value and value not in SECRET_VALUES:
        SECRET_VALUES.append(value)


def sanitize(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = str(k).lower()
            if key in SENSITIVE_KEYS:
                out[k] = "***REDACTED***"
            elif key == "base64_data" and isinstance(v, str):
                out[k] = f"<base64 已省略，共 {len(v)} 字符>"
            else:
                out[k] = sanitize(v)
        return out
    if isinstance(obj, list):
        return [sanitize(item) for item in obj]
    if isinstance(obj, str):
        text = obj
        for secret in SECRET_VALUES:
            text = text.replace(secret, "***REDACTED***")
        return text
    return obj


class ProbeLogger:
    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose

    def _emit(self, level: str, message: str, args) -> None:
        text = " ".join(str(x) for x in (message,) + args) if args else str(message)
        print(f"[SDK {level}] {sanitize(text)}", flush=True)

    def debug(self, message: str, *args) -> None:
        if self.verbose:
            self._emit("DEBUG", message, args)

    def info(self, message: str, *args) -> None:
        self._emit("INFO", message, args)

    def warn(self, message: str, *args) -> None:
        self._emit("WARN", message, args)

    def warning(self, message: str, *args) -> None:
        self._emit("WARN", message, args)

    def error(self, message: str, *args) -> None:
        self._emit("ERROR", message, args)


def load_config() -> tuple[dict, str, str]:
    cfg_path = Path(__file__).resolve().parent / "config.local.json"
    cfg: dict = {}
    if cfg_path.exists():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] config.local.json 解析失败：{exc}")
            sys.exit(2)

    bot_id = (os.getenv("WECOM_BOT_ID") or str(cfg.get("bot_id") or "")).strip()
    secret = (os.getenv("WECOM_BOT_SECRET") or str(cfg.get("secret") or "")).strip()
    if not bot_id or not secret:
        print("[错误] 缺少机器人凭据 bot_id / secret。")
        print("       方式 A：set WECOM_BOT_ID=... / set WECOM_BOT_SECRET=...")
        print("       方式 B：复制 config.example.json 为 config.local.json 再填。")
        print("       只填测试机器人的凭据。")
        sys.exit(2)
    return cfg, bot_id, secret


def parse_errcode(exc: Exception) -> tuple[str, str]:
    text = str(exc)
    match = re.search(r"errcode=(-?\d+)", text)
    errcode = match.group(1) if match else ""
    msg_match = re.search(r"errmsg=([^,\)]*)", text)
    errmsg = msg_match.group(1).strip() if msg_match else text
    return errcode, errmsg


def make_minimal_pdf(text_lines: list[str]) -> bytes:
    """生成一个 1 页的最小 PDF，仅用于上传测试（不含任何真实业务数据）。"""
    ops = ["BT", "/F1 18 Tf", "72 760 Td", "20 TL"]
    for line in text_lines:
        safe = line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
        ops.append(f"({safe}) Tj T*")
    ops.append("ET")
    content = ("\n".join(ops) + "\n").encode("latin-1", "replace")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
    ]

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"

    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode()
    return bytes(out)


class UploadProbe:
    def __init__(self, args, bot_id: str, secret: str) -> None:
        self.args = args
        self.client = WSClient(
            WSClientOptions(
                bot_id=bot_id, secret=secret, logger=ProbeLogger(args.verbose)
            )
        )
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.result_path = RESULTS_DIR / f"p4_upload_{stamp}.json"
        self.log_data: dict = {
            "探针": "P4 uploadMedia 三步移植",
            "时间": datetime.now().isoformat(timespec="seconds"),
            "参数": {
                "type": args.type,
                "chunk_size": CHUNK_SIZE,
                "chunk_index_base": args.chunk_index_base,
                "chunk_index_base状态": "未确认（Node 实现为 0 基，类型注释写 1 基）",
            },
            "步骤": [],
        }
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.stop = asyncio.Event()
        self.authed = asyncio.Event()
        self.auth_failed = False
        self.client.on("authenticated", lambda: self.authed.set())
        self.client.on("message", self._on_message)
        self.client.on("disconnected", lambda reason: log(f"连接断开：{reason}"))
        self.client.on("error", self._on_error)

    def _on_error(self, exc: Exception) -> None:
        text = str(exc)
        log(f"[错误] SDK 报错：{sanitize(text)}")
        if "Authentication failed" in text:
            self.auth_failed = True
            log("       → 凭据不对或机器人已停用（853000 = invalid bot_id or secret）。")
            self.authed.set()

    def _on_message(self, frame: dict) -> None:
        body = frame.get("body") or {}
        if body.get("msgtype"):
            self.incoming.put_nowait(frame)

    # -- 三步上传 ---------------------------------------------------------- #
    async def _ws_call(self, cmd: str, body: dict, step_name: str) -> dict:
        """
        通过 SDK 的 WebSocket 通道发一帧并等回执。

        注意：这里用的是 SDK 的私有方法 _ws_manager.send_reply，
        因为官方 Python SDK 没有暴露 upload media 的公开方法。
        升级 SDK 后若该私有方法改名，这里会直接报错，请对照新版本源码调整。
        """
        req_id = generate_req_id(cmd)
        log(f"→ 发送 {step_name}：cmd={cmd} req_id={req_id}")
        ack = await self.client._ws_manager.send_reply(req_id, body, cmd)  # noqa: SLF001
        self.log_data["步骤"].append(
            {
                "步骤": step_name,
                "cmd": cmd,
                "req_id": req_id,
                "请求body": sanitize(body),
                "响应": sanitize(ack),
            }
        )
        self._flush_log()
        return ack if isinstance(ack, dict) else {}

    def _flush_log(self) -> None:
        self.result_path.write_text(
            json.dumps(sanitize(self.log_data), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    async def upload(self, data: bytes, filename: str) -> dict:
        total_size = len(data)
        total_chunks = (total_size + CHUNK_SIZE - 1) // CHUNK_SIZE or 1
        md5_hex = hashlib.md5(data).hexdigest()

        log("=" * 72)
        log(f"文件：{filename}  大小：{total_size} 字节  分片数：{total_chunks}")
        log(f"MD5：{md5_hex}（TODO U2：md5 是否必填未确认，本脚本默认传）")
        log(f"分片基址：{self.args.chunk_index_base}（TODO U1：未确认，默认 0 与 Node 实现一致）")
        log("=" * 72)

        if total_chunks > MAX_CHUNKS:
            print(f"[错误] 分片数 {total_chunks} 超过 {MAX_CHUNKS}（约 50MB 上限，U3 未确认）。")
            print("       这是 Node SDK 的本地校验值，不是服务端返回；请换小文件测试。")
            return {"ok": False, "阶段": "本地校验", "原因": "分片数超限"}

        # ---- 第 1 步：init ----
        init_body = {
            "type": self.args.type,
            "filename": filename,
            "total_size": total_size,
            "total_chunks": total_chunks,
            "md5": md5_hex,
        }
        log("[1/3] 初始化上传（init）……")
        try:
            ack = await self._ws_call(CMD_INIT, init_body, "init")
        except Exception as exc:  # noqa: BLE001
            code, msg = parse_errcode(exc)
            log(f"❌ init 失败：errcode={code or '-'} {sanitize(msg)}")
            return {"ok": False, "阶段": "init", "errcode": code, "errmsg": msg}

        if ack.get("errcode", 0) not in (0, None):
            log(f"❌ init 失败：errcode={ack.get('errcode')} {ack.get('errmsg')}")
            return {"ok": False, "阶段": "init", "errcode": ack.get("errcode")}

        upload_id = str((ack.get("body") or {}).get("upload_id") or "")
        if not upload_id:
            log("❌ init 响应里没有 body.upload_id，无法继续。响应已落盘。")
            log(f"   原始响应：{sanitize(ack)}")
            return {"ok": False, "阶段": "init", "原因": "无 upload_id"}
        log(f"✅ init 成功，upload_id={upload_id}")

        # ---- 第 2 步：chunk ----
        log(f"[2/3] 分片上传（chunk × {total_chunks}，串行执行）……")
        for index in range(total_chunks):
            start = index * CHUNK_SIZE
            end = min(start + CHUNK_SIZE, total_size)
            chunk = data[start:end]
            chunk_index = index + self.args.chunk_index_base
            chunk_body = {
                "upload_id": upload_id,
                "chunk_index": chunk_index,
                "base64_data": base64.b64encode(chunk).decode("ascii"),
            }
            log(f"    · 分片 {index + 1}/{total_chunks}：chunk_index={chunk_index} "
                f"原始 {len(chunk)} 字节")
            attempts = 0
            while True:
                attempts += 1
                try:
                    ack = await self._ws_call(
                        CMD_CHUNK, chunk_body, f"chunk[{chunk_index}]"
                    )
                    if ack.get("errcode", 0) in (0, None):
                        break
                    raise RuntimeError(
                        f"errcode={ack.get('errcode')} errmsg={ack.get('errmsg')}"
                    )
                except Exception as exc:  # noqa: BLE001
                    code, msg = parse_errcode(exc)
                    if attempts >= 3:
                        log(f"❌ 分片 {chunk_index} 连续失败：errcode={code or '-'} {sanitize(msg)}")
                        return {
                            "ok": False,
                            "阶段": "chunk",
                            "chunk_index": chunk_index,
                            "errcode": code,
                            "errmsg": msg,
                        }
                    backoff = 0.5 * attempts
                    log(f"    ⚠ 分片 {chunk_index} 第 {attempts} 次失败，"
                        f"{backoff}s 后重试（errcode={code or '-'}）")
                    await asyncio.sleep(backoff)
        log("✅ 分片全部上传完成")

        # ---- 第 3 步：finish ----
        log("[3/3] 完成上传（finish）……")
        try:
            ack = await self._ws_call(CMD_FINISH, {"upload_id": upload_id}, "finish")
        except Exception as exc:  # noqa: BLE001
            code, msg = parse_errcode(exc)
            log(f"❌ finish 失败：errcode={code or '-'} {sanitize(msg)}")
            return {"ok": False, "阶段": "finish", "errcode": code, "errmsg": msg}

        body = ack.get("body") or {}
        media_id = str(body.get("media_id") or "")
        if ack.get("errcode", 0) not in (0, None) or not media_id:
            log(f"❌ finish 失败：errcode={ack.get('errcode')} "
                f"{ack.get('errmsg')} media_id={media_id or '(空)'}")
            return {"ok": False, "阶段": "finish", "errcode": ack.get("errcode")}

        log(f"✅ finish 成功，media_id={media_id}")
        log(f"   （官方类型注释称 media_id 3 天内有效，TODO U4 未实测）")
        return {
            "ok": True,
            "media_id": media_id,
            "type": body.get("type"),
            "created_at": body.get("created_at"),
            "upload_id": upload_id,
            "total_chunks": total_chunks,
            "total_size": total_size,
        }

    # -- 发文件 ------------------------------------------------------------ #
    async def reply_file(self, media_id: str) -> dict:
        log("等待一条消息作为被动回复的触发（请在群里发任意一条消息）……")
        try:
            frame = await asyncio.wait_for(self.incoming.get(), timeout=self.args.wait)
        except asyncio.TimeoutError:
            log(f"⚠ {self.args.wait} 秒内没收到触发消息，跳过『被动回复文件』。")
            return {"ok": False, "原因": "等触发消息超时"}

        body = frame.get("body") or {}
        log(f"收到触发消息（chattype={body.get('chattype')}），正在回复文件……")
        try:
            ack = await self.client.reply(
                frame, {"msgtype": "file", "file": {"media_id": media_id}}
            )
        except Exception as exc:  # noqa: BLE001
            code, msg = parse_errcode(exc)
            log(f"❌ 被动回复文件失败：errcode={code or '-'} {sanitize(msg)}")
            return {"ok": False, "errcode": code, "errmsg": msg}

        code = ack.get("errcode", 0) if isinstance(ack, dict) else 0
        log(f"{'✅' if code in (0, None) else '❌'} 被动回复文件：errcode={code}")
        return {"ok": code in (0, None), "errcode": code, "ack": sanitize(ack)}

    async def send_file(self, target: str, media_id: str) -> dict:
        log(f"主动发送文件到 {target}（群填 chatid，单聊填 userid）……")
        try:
            ack = await self.client.send_message(
                target, {"msgtype": "file", "file": {"media_id": media_id}}
            )
        except Exception as exc:  # noqa: BLE001
            code, msg = parse_errcode(exc)
            log(f"❌ 主动发送失败：errcode={code or '-'} {sanitize(msg)}")
            return {"ok": False, "errcode": code, "errmsg": msg}

        code = ack.get("errcode", 0) if isinstance(ack, dict) else 0
        log(f"{'✅' if code in (0, None) else '❌'} 主动发送文件：errcode={code}")
        return {"ok": code in (0, None), "errcode": code, "ack": sanitize(ack)}

    # -- 主流程 ------------------------------------------------------------ #
    async def run(self) -> None:
        path = Path(self.args.pdf)
        if not path.exists():
            print(f"[错误] 文件不存在：{path}")
            return
        data = path.read_bytes()
        if not data:
            print(f"[错误] 文件是空的：{path}")
            return

        log("正在建立长连接……")
        try:
            await self.client.connect()
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 连接失败：{exc}")
            return

        await asyncio.sleep(0.5)
        try:
            await asyncio.wait_for(self.authed.wait(), timeout=10)
        except asyncio.TimeoutError:
            print("[错误] 10 秒内没有完成认证，退出。检查网络与凭据。")
            return
        if self.auth_failed:
            print("[错误] 认证失败，退出（不要把这条结果记成『上传失败』，它根本没走到上传）。")
            return

        uploaded = await self.upload(data, path.name)
        self.log_data["上传结果"] = sanitize(uploaded)
        self._flush_log()

        if uploaded.get("ok"):
            media_id = uploaded["media_id"]
            print("-" * 72)
            print(f"media_id = {media_id}")
            print("下一步可选：")
            print(f"  python p2_reply_window.py --mode file --media-id {media_id}")
            print(f"  python p4_upload_media.py --pdf {path.name} --send-to <chatid>")
            print("-" * 72)

            if self.args.reply:
                result = await self.reply_file(media_id)
                self.log_data["被动回复文件"] = sanitize(result)
            if self.args.send_to:
                result = await self.send_file(self.args.send_to, media_id)
                self.log_data["主动发送文件"] = sanitize(result)

        self._flush_log()
        print("=" * 72)
        print(f"P4 结果已落盘：{self.result_path}")
        print("把三步的请求字段/响应/errcode 填进《结果记录表.md》P4 表；")
        print("U1~U6 未确认项按表里『验证方法』逐条补测，别直接当结论。")
        print("=" * 72)
        try:
            self.client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.3)


NODE_SPEC = """\
Node 版 @wecom/aibot-node-sdk 1.0.7 的 uploadMedia 三步（源码 + 类型定义）：

  1) aibot_upload_media_init
     body = { type, filename, total_size, total_chunks, md5 }
     -> body.upload_id
  2) aibot_upload_media_chunk   （可并发；每片 Base64 编码前 ≤ 512KB；最多 100 片）
     body = { upload_id, chunk_index, base64_data }
     -> errcode=0
  3) aibot_upload_media_finish
     body = { upload_id }
     -> body.media_id / body.type / body.created_at

  发文件（拿到 media_id 后）：
    被动回复 aibot_respond_msg  { msgtype:'file', file:{ media_id } }
    主动发送 aibot_send_msg     { chatid, msgtype:'file', file:{ media_id } }

未确认项：
  U1 chunk_index 基址（类型注释说 1 基，Node 实现用 0 基）
  U2 md5 是否必填（类型标可选，Node 实际总是传）
  U3 100 片 / ~50MB 上限是否为服务端硬限制
  U4 media_id 有效期是否真的 3 天
  U5 单分片 512KB 是否为服务端上限
  U6 是否存在 REST 版上传接口（Node SDK 走 WS，未发现 REST）
"""


def http_draft() -> int:
    """HTTP 草案：只说明未确认项，不伪造端点、不发起请求。"""
    print(NODE_SPEC)
    print("-" * 72)
    print("关于「用 requests/httpx 写等价实现」：")
    print("  官方 Node SDK 的 uploadMedia 走 WebSocket 帧（cmd=aibot_upload_media_*），")
    print("  不是 REST 调用；官方 Python SDK 1.0.2 也没有上传方法。")
    print("  因此不存在可以直接照抄的 HTTP 等价实现。")
    print()
    print("  如果你坚持要 HTTP 版，需要先实测确认下面这些（全部标『未确认』）：")
    print("    T1 上传端点 URL 与鉴权方式（access_token？bot 凭据？）——未确认")
    print("    T2 分片是 multipart/form-data 还是 JSON+Base64——未确认")
    print("    T3 字段名是否与 WS 帧一致（type/filename/total_size/...）——未确认")
    print("    T4 返回体里 media_id 的字段路径——未确认")
    print()
    print("  验证方法：用 Node 版跑一次 uploadMedia，同时对进程做抓包")
    print("  （mitmproxy / Wireshark），看是否存在 HTTPS 请求；若全部是 WSS，")
    print("  就说明只有 WS 通道，HTTP 草案不成立，直接用本脚本的 WS 实现。")
    print()
    print("  本脚本的 POST 草案骨架（默认不执行，端点未确认）：")
    print("""
    import requests
    endpoint = os.environ.get("WECOM_UPLOAD_HTTP_ENDPOINT", "")  # TODO T1 未确认
    if not endpoint:
        raise SystemExit("端点未确认，拒绝编造请求")
    resp = requests.post(
        endpoint,
        headers={"Authorization": f"Bearer {os.environ['WECOM_ACCESS_TOKEN']}"},  # TODO T1
        json={  # TODO T2/T3：字段名与编码方式均未确认
            "type": "file",
            "filename": name,
            "total_size": len(data),
            "total_chunks": chunks,
            "md5": md5_hex,
        },
        timeout=15,
    )
    media_id = resp.json().get("media_id")  # TODO T4 未确认
""")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="P4 uploadMedia 三步移植验证")
    parser.add_argument("--pdf", default="", help="要上传的小文件（默认自动生成测试 PDF）")
    parser.add_argument("--type", default="file", choices=["file", "image", "voice", "video"])
    parser.add_argument("--reply", action="store_true", help="上传后被动回复一条文件消息")
    parser.add_argument("--send-to", default="", help="上传后主动发送到该 chatid/userid")
    parser.add_argument("--wait", type=int, default=300, help="等待触发消息的秒数")
    parser.add_argument(
        "--chunk-index-base",
        type=int,
        default=0,
        choices=[0, 1],
        help="分片序号基址，默认 0（与 Node 实现一致）；1 用于实测另一口径",
    )
    parser.add_argument("--show-spec", action="store_true", help="只打印 Node 三步协议")
    parser.add_argument("--http-draft", action="store_true", help="打印 HTTP 草案与未确认项")
    parser.add_argument("--sample-only", action="store_true", help="只生成测试 PDF 就退出")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if args.show_spec:
        print(NODE_SPEC)
        return 0
    if args.http_draft:
        return http_draft()

    if not args.pdf:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        args.pdf = str(RESULTS_DIR / "sample_test.pdf")
        if not Path(args.pdf).exists():
            Path(args.pdf).write_bytes(
                make_minimal_pdf(
                    [
                        "M0 PROBE TEST FILE",
                        "NOT AN INVOICE",
                        "For uploadMedia verification only.",
                    ]
                )
            )
        print(f"[提示] 未指定 --pdf，已生成测试文件：{args.pdf}")
    if args.sample_only:
        print("已生成测试文件，退出。")
        return 0

    _cfg, bot_id, secret = load_config()
    register_secret(secret)

    print("=" * 72)
    print("P4 uploadMedia 三步移植验证（只连测试机器人）")
    print("新连接会踢掉同一机器人的旧连接。")
    print("=" * 72)

    probe = UploadProbe(args=args, bot_id=bot_id, secret=secret)
    try:
        asyncio.run(probe.run())
    except KeyboardInterrupt:
        print("\n[中断] 收到 Ctrl+C，已上传到哪一步见 results/ 下的 JSON。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
