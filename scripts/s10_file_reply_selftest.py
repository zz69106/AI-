#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S10 真机自检：用**生产代码**把一份 PDF 被动回复到企微群/单聊。

与 m0-probe/p4_upload_media.py 的区别：

- p4 是"协议探针"，用来确认字段、chunk_index 基址、md5 是否必填；
- 本脚本直接调用 ``app.gateway.wecom_media.MediaUploader`` 与
  ``app.gateway.wecom_reply.AibotReplySink``，验证**实际要上线的代码**。

只连测试机器人（新连接会踢掉同一机器人的旧连接）：

    set WECOM_BOT_ID=测试机器人bot_id
    set WECOM_BOT_SECRET=测试机器人secret

    :: 1) 先按默认口径跑一遍（0 基、带 md5、512KB 分片）
    python scripts/s10_file_reply_selftest.py

    :: 2) 实测 1 基址（U1）
    python scripts/s10_file_reply_selftest.py --chunk-index-base 1

    :: 3) 实测不传 md5（U2）
    python scripts/s10_file_reply_selftest.py --no-md5

    :: 4) 指定文件
    python scripts/s10_file_reply_selftest.py --pdf D:\\test\\small.pdf

跑法：脚本连接成功后，**在测试群里发一条任意消息**作为被动回复的触发；
脚本收到后上传 PDF，再用同一条消息的 req_id 回一个 ``msgtype=file``。
去群里确认是否真的收到 PDF，把结果填进 docs/S10-发票文件回传.md 的「未确认项」。

未确认项（结果没出来前不要写成结论）：

- U1 chunk_index 0 基 / 1 基；
- U2 md5 是否必填；
- U3 100 片 / ~50MB 是否服务端硬限制；
- U4 media_id 有效期是否 3 天；
- U5 单分片 512KB 是否服务端上限；
- U6 是否存在 REST 上传（当前只走 WS）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.gateway.wecom_media import (  # noqa: E402
    AibotUploadFrames,
    MediaUploadError,
    MediaUploader,
    UploadOptions,
)
from app.gateway.wecom_reply import AibotReplySink  # noqa: E402


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def make_minimal_pdf(lines: list[str]) -> bytes:
    """最小 1 页 PDF：只用于上传/回传验证，不含任何真实发票数据。"""
    ops = ["BT", "/F1 18 Tf", "72 760 Td", "20 TL"]
    for line in lines:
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


class _QuietLogger:
    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose

    def _emit(self, level: str, message: str, args) -> None:
        text = " ".join(str(x) for x in (message,) + args) if args else str(message)
        secret = os.getenv("WECOM_BOT_SECRET") or ""
        if secret:
            text = text.replace(secret, "***")
        print(f"[SDK {level}] {text}", flush=True)

    def debug(self, message: str, *args) -> None:
        if self.verbose:
            self._emit("DEBUG", message, args)

    def info(self, message: str, *args) -> None:
        self._emit("INFO", message, args)

    def warn(self, message: str, *args) -> None:
        self._emit("WARN", message, args)

    warning = warn

    def error(self, message: str, *args) -> None:
        self._emit("ERROR", message, args)


def _mask(value: str) -> str:
    text = str(value or "")
    return f"{text[:6]}***" if len(text) > 6 else "***"


async def run(args: argparse.Namespace) -> int:
    path = Path(args.pdf) if args.pdf else None
    if path is not None and not path.exists():
        print(f"[错误] 文件不存在：{path}")
        return 2
    data = path.read_bytes() if path is not None else make_minimal_pdf(
        ["S10 FILE REPLY SELFTEST", "NOT AN INVOICE", "For A-channel verification only."]
    )
    filename = path.name if path is not None else "s10_selftest_not_invoice.pdf"
    if not data:
        print("[错误] 文件为空")
        return 2

    options = UploadOptions(
        chunk_size=args.chunk_size,
        max_chunks=args.max_chunks,
        chunk_index_base=args.chunk_index_base,
        include_md5=not args.no_md5,
        max_attempts=args.max_attempts,
    )
    log(
        f"文件 {filename}  {len(data)} 字节  md5={hashlib.md5(data).hexdigest()}  "
        f"分片={options.chunk_size}  基址={options.chunk_index_base}  "
        f"md5={'发送' if options.include_md5 else '省略'}"
    )
    if args.dry_run:
        log("--dry-run：只打印计划，不连接、不上传。")
        return 0

    bot_id = (os.getenv("WECOM_BOT_ID") or "").strip()
    secret = (os.getenv("WECOM_BOT_SECRET") or "").strip()
    if not bot_id or not secret:
        print("[错误] 缺少 WECOM_BOT_ID / WECOM_BOT_SECRET 环境变量（只填测试机器人）。")
        return 2

    try:
        from aibot import WSClient, WSClientOptions
    except ImportError:
        print("[错误] 未安装 wecom-aibot-python-sdk：pip install -r requirements.txt")
        return 2

    client = WSClient(
        WSClientOptions(
            bot_id=bot_id,
            secret=secret,
            logger=_QuietLogger(args.verbose),
        )
    )
    authed = asyncio.Event()
    incoming: asyncio.Queue = asyncio.Queue()
    auth_failed = False

    def on_authenticated() -> None:
        authed.set()

    def on_error(error: Exception) -> None:
        nonlocal auth_failed
        text = str(error)
        if "authentication failed" in text.lower() or "认证失败" in text:
            auth_failed = True
            authed.set()

    def on_message(frame: dict) -> None:
        body = frame.get("body") or {}
        if body.get("msgtype"):
            incoming.put_nowait(frame)

    client.on("authenticated", on_authenticated)
    client.on("error", on_error)
    client.on("message", on_message)

    log("连接测试机器人……（新连接会踢掉同一机器人的旧连接）")
    await client.connect()
    try:
        await asyncio.wait_for(authed.wait(), timeout=15)
        if auth_failed:
            print("[错误] 认证失败：检查 Bot ID / Secret，或机器人是否已停用。")
            return 3

        log("等待触发消息：请在测试群里发一条任意消息（被动回复要用它的 req_id）……")
        try:
            frame = await asyncio.wait_for(incoming.get(), timeout=args.wait)
        except asyncio.TimeoutError:
            print(f"[失败] {args.wait} 秒内没收到消息，无法做被动回复。")
            return 4
        body = frame.get("body") or {}
        log(
            "收到触发消息：chattype=%s chatid=%s msgid=%s"
            % (
                body.get("chattype") or "",
                body.get("chatid") or "(空)",
                body.get("msgid") or "",
            )
        )

        uploader = MediaUploader(AibotUploadFrames(client), options=options)
        try:
            media = await uploader.upload(data, filename, media_type=args.media_type)
        except MediaUploadError as exc:
            print(
                f"[失败] 上传失败：{exc.code} retryable={exc.retryable} "
                f"stage={exc.stage} errcode={exc.errcode or '-'}"
            )
            print(f"       {exc.message}")
            return 5
        log(
            f"上传成功：media_id={_mask(media.media_id)} upload_id={_mask(media.upload_id)} "
            f"分片={media.total_chunks}"
        )

        sink = AibotReplySink(client)
        try:
            await sink.send_file(frame, media.media_id)
        except Exception as exc:  # noqa: BLE001
            print(f"[失败] 文件被动回复失败：{type(exc).__name__}: {exc}")
            return 6

        log("已发送文件被动回复。请回企微确认是否收到 PDF（客户端可见性需人眼确认）。")
        return 0
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(0.3)


def main() -> int:
    parser = argparse.ArgumentParser(description="S10 发票文件回传真机自检（只连测试机器人）")
    parser.add_argument("--pdf", default="", help="要回传的 PDF；默认生成 NOT AN INVOICE 占位文件")
    parser.add_argument("--media-type", default="file", choices=["file", "image", "voice", "video"])
    parser.add_argument("--chunk-size", type=int, default=512 * 1024, help="分片字节数（上限 512KB）")
    parser.add_argument("--max-chunks", type=int, default=100, help="分片数上限（U3 未确认）")
    parser.add_argument(
        "--chunk-index-base", type=int, default=0, choices=[0, 1], help="U1：分片序号基址"
    )
    parser.add_argument("--no-md5", action="store_true", help="U2：init 不发送 md5")
    parser.add_argument("--max-attempts", type=int, default=3, help="网络类失败重试次数")
    parser.add_argument("--wait", type=int, default=300, help="等待触发消息的秒数")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不连接")
    parser.add_argument("--verbose", action="store_true", help="打印 SDK DEBUG 日志")
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
