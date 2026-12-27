#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P1 长连接四元组探针
===================

目标：确认企业微信智能机器人（WebSocket 长连接通道）推过来的消息里，
      chatid / chattype / from.userid / msgid 这四个字段到底有没有、长什么样。

做法：
  1. 用官方 SDK wecom-aibot-python-sdk 建立一条长连接（只用测试机器人）。
  2. 每收到一条消息，打印四元组，并把 SDK 返回的原始帧完整落盘成 JSON。
  3. 统计 msgid 是否稳定（是否重复投递 / 同内容是否换新 msgid），
     判断 from.userid 是明文（形如 zhangsan）还是密文（长串）。
  4. 记录连接建立 / 认证 / 断开 / 重连次数。

重要：长连接是「同一个机器人的单实例通道」，新连接会把旧连接踢掉。
      所以只能在测试机器人上跑，别拿生产机器人在用的凭据来跑。

用法：
  python p1_fields_probe.py                 # 跑 15 分钟或按 Ctrl+C 结束
  python p1_fields_probe.py --duration 300  # 只跑 5 分钟
  python p1_fields_probe.py --verbose       # 同时打印 SDK 的 debug 日志

跑的时候请用测试成员在企业微信里给机器人发 3~5 条消息（群聊 + 单聊各发几条）。
结束时会在 results/ 下生成：
  p1_raw_frames_<时间>.json   原始帧（结构完整，敏感值已打码）
  p1_summary_<时间>.json      四元组与结论汇总
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    from aibot import WSClient, WSClientOptions
except ImportError:
    print("[错误] 未安装官方 SDK wecom-aibot-python-sdk。")
    print("       请先执行：pip install -r requirements.txt")
    sys.exit(2)


RESULTS_DIR = Path(__file__).resolve().parent / "results"

# 出现在帧里需要打码的字段名（字段名保留，值替换掉，方便核对结构）
SENSITIVE_KEYS = {
    "secret",
    "token",
    "access_token",
    "aeskey",
    "aes_key",
    "encoding_aes_key",
    "password",
}
SECRET_VALUES: list[str] = []


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def register_secret(value: str) -> None:
    if value and value not in SECRET_VALUES:
        SECRET_VALUES.append(value)


def sanitize(obj):
    """递归打码：字段名保留，敏感字段值替换为 ***REDACTED***。"""
    if isinstance(obj, dict):
        return {
            k: ("***REDACTED***" if str(k).lower() in SENSITIVE_KEYS else sanitize(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [sanitize(item) for item in obj]
    if isinstance(obj, str):
        text = obj
        for secret in SECRET_VALUES:
            text = text.replace(secret, "***REDACTED***")
        return text
    return obj


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(sanitize(data), ensure_ascii=False, indent=2), encoding="utf-8"
    )


class ProbeLogger:
    """替换 SDK 默认 logger：只保留 info/warn/error，且输出前先脱敏。"""

    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose

    def _emit(self, level: str, message: str, args) -> None:
        text = " ".join(str(x) for x in (message,) + args) if args else str(message)
        for secret in SECRET_VALUES:
            text = text.replace(secret, "***REDACTED***")
        print(f"[SDK {level}] {text}", flush=True)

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
    """读取凭据：环境变量优先，其次 config.local.json（该文件不进版本库）。"""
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
        print("       方式 A（推荐，临时）：")
        print("         set WECOM_BOT_ID=你的测试机器人ID")
        print("         set WECOM_BOT_SECRET=你的测试机器人Secret")
        print("       方式 B：把 config.example.json 复制成 config.local.json 再填。")
        print("       注意：只填测试机器人的凭据，别用生产机器人。")
        sys.exit(2)

    return cfg, bot_id, secret


PLAIN_USERID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]{0,31}$")
CIPHER_USERID_RE = re.compile(r"^(?:[0-9a-fA-F]{24,}|[A-Za-z0-9+/=_\-]{32,})$")


def classify_userid(userid: str) -> str:
    """按形态粗判明文/密文，最终以人工复核为准（写进记录表）。"""
    if not userid:
        return "缺失"
    if PLAIN_USERID_RE.fullmatch(userid):
        return "明文"
    if CIPHER_USERID_RE.fullmatch(userid):
        return "密文(疑似)"
    return "待人工确认"


# --------------------------------------------------------------------------- #
# 探针主体
# --------------------------------------------------------------------------- #
class FieldsProbe:
    def __init__(self, bot_id: str, secret: str, verbose: bool) -> None:
        self.bot_id = bot_id
        self.logger = ProbeLogger(verbose=verbose)
        self.client = WSClient(
            WSClientOptions(bot_id=bot_id, secret=secret, logger=self.logger)
        )
        self.started_at = datetime.now().isoformat(timespec="seconds")
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        self.raw_path = RESULTS_DIR / f"p1_raw_frames_{stamp}.json"
        self.summary_path = RESULTS_DIR / f"p1_summary_{stamp}.json"

        self.raw_frames: list[dict] = []
        self.messages: list[dict] = []
        self.events: list[dict] = []
        self.connection: dict = {
            "connected_at": [],
            "authenticated_at": [],
            "disconnected": [],
            "reconnect_count": 0,
            "reconnect_attempts": [],
        }
        self.msgid_seen: dict[str, int] = {}
        self.duplicate_msgids: list[str] = []
        self.content_to_msgid: dict[str, str] = {}
        self.same_content_new_msgid = 0
        self.userid_types: dict[str, int] = {}
        self.chattype_count: dict[str, int] = {}
        self.chatid_missing = 0
        self.sequence = 0
        self._finalized = False
        self.auth_failed = False
        self.stop = asyncio.Event()
        self._bind()

    # -- 事件绑定 ---------------------------------------------------------- #
    def _bind(self) -> None:
        self.client.on("connected", self._on_connected)
        self.client.on("authenticated", self._on_authenticated)
        self.client.on("disconnected", self._on_disconnected)
        self.client.on("reconnecting", self._on_reconnecting)
        self.client.on("error", self._on_error)
        self.client.on("message", self._on_message)
        self.client.on("event", self._on_event)

    def _on_connected(self) -> None:
        ts = datetime.now().isoformat(timespec="seconds")
        self.connection["connected_at"].append(ts)
        log("① WebSocket 连接已建立（connected）")

    def _on_authenticated(self) -> None:
        ts = datetime.now().isoformat(timespec="seconds")
        self.connection["authenticated_at"].append(ts)
        log("② 认证成功（authenticated）—— 现在去企微给机器人发消息")
        log("   提示：长连接是单实例通道，若另一个进程也用同一机器人，会互相踢下线")

    def _on_disconnected(self, reason: str) -> None:
        ts = datetime.now().isoformat(timespec="seconds")
        self.connection["disconnected"].append({"at": ts, "reason": str(reason)})
        log(f"③ 连接断开（disconnected）：{reason}")

    def _on_reconnecting(self, attempt: int) -> None:
        self.connection["reconnect_count"] += 1
        self.connection["reconnect_attempts"].append(
            {"at": datetime.now().isoformat(timespec="seconds"), "attempt": attempt}
        )
        log(f"④ 正在重连（第 {attempt} 次）")

    def _on_error(self, error: Exception) -> None:
        text = str(error)
        log(f"[错误] SDK 报错：{sanitize(text)}")
        if "Authentication failed" in text:
            self.auth_failed = True
            log("       → 凭据不对或机器人已停用（853000 = invalid bot_id or secret）。")
            log("       → 确认 config.local.json / 环境变量里填的是测试机器人的 bot_id 与 secret。")
            self.stop.set()

    # -- 消息处理 ---------------------------------------------------------- #
    def _on_message(self, frame: dict) -> None:
        body = frame.get("body") or {}
        if not body or not isinstance(body, dict):
            # 心跳/回执等非消息帧也会走到这里，直接忽略
            return
        if not body.get("msgtype"):
            return

        received_at = datetime.now().isoformat(timespec="seconds")
        self.raw_frames.append({"received_at": received_at, "frame": frame})
        write_json(self.raw_path, self.raw_frames)

        from_info = body.get("from") or {}
        userid = str(from_info.get("userid") or "")
        chatid = str(body.get("chatid") or "")
        chattype = str(body.get("chattype") or "缺失")
        msgid = str(body.get("msgid") or "")

        self.sequence += 1
        self.chattype_count[chattype] = self.chattype_count.get(chattype, 0) + 1
        if not chatid:
            self.chatid_missing += 1

        # msgid 稳定性：同一个 msgid 出现两次 = 重复投递；同内容不同 msgid = 不幂等
        duplicate = False
        if msgid:
            self.msgid_seen[msgid] = self.msgid_seen.get(msgid, 0) + 1
            duplicate = self.msgid_seen[msgid] > 1
            if duplicate:
                self.duplicate_msgids.append(msgid)

        content_key = self._content_key(body)
        content_new_msgid = False
        if content_key:
            previous = self.content_to_msgid.get(content_key)
            if previous and previous != msgid:
                content_new_msgid = True
                self.same_content_new_msgid += 1
            self.content_to_msgid[content_key] = msgid

        userid_type = classify_userid(userid)
        self.userid_types[userid_type] = self.userid_types.get(userid_type, 0) + 1

        record = {
            "序号": self.sequence,
            "采集时间": received_at,
            "chattype": chattype,
            "chatid": chatid,
            "from.userid": userid,
            "userid形态": userid_type,
            "msgid": msgid,
            "msgtype": body.get("msgtype"),
            "msgid重复": duplicate,
            "同内容新msgid": content_new_msgid,
            "body字段": sorted(body.keys()),
        }
        self.messages.append(record)

        print("-" * 72, flush=True)
        log(f"收到第 {self.sequence} 条消息")
        print(f"    chattype : {chattype}", flush=True)
        print(f"    chatid   : {chatid or '(空)'}", flush=True)
        print(f"    from.userid : {userid or '(空)'}  → 形态：{userid_type}", flush=True)
        print(f"    msgid    : {msgid or '(空)'}", flush=True)
        print(f"    msgtype  : {body.get('msgtype')}", flush=True)
        print(f"    body 字段: {sorted(body.keys())}", flush=True)
        if duplicate:
            print("    ⚠ 这个 msgid 之前出现过 → 存在重复投递", flush=True)
        if content_new_msgid:
            print("    ⚠ 与之前一条内容相同但 msgid 不同 → 重试会换 msgid", flush=True)
        if not chatid:
            print("    ⚠ 这条没有 chatid（按官方类型定义，chatid 仅群聊返回）", flush=True)

    def _on_event(self, frame: dict) -> None:
        body = frame.get("body") or {}
        event = body.get("event") or {}
        event_type = event.get("eventtype") if isinstance(event, dict) else None
        record = {
            "采集时间": datetime.now().isoformat(timespec="seconds"),
            "eventtype": event_type,
            "body": body,
        }
        self.events.append(record)
        self.raw_frames.append({"received_at": record["采集时间"], "frame": frame})
        write_json(self.raw_path, self.raw_frames)
        log(f"收到事件回调：eventtype={event_type}（原始帧已落盘）")

    @staticmethod
    def _content_key(body: dict) -> str:
        msgtype = body.get("msgtype")
        if msgtype == "text":
            text = (body.get("text") or {}).get("content") or ""
            return f"text|{body.get('chatid')}|{body.get('chattype')}|{text}"
        if msgtype == "mixed":
            items = (body.get("mixed") or {}).get("msg_item") or []
            return f"mixed|{json.dumps(items, ensure_ascii=False, sort_keys=True)}"
        return ""

    # -- 汇总 -------------------------------------------------------------- #
    def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        userid_conclusion = "未观测到消息"
        if self.userid_types:
            userid_conclusion = "；".join(
                f"{k}×{v}" for k, v in sorted(self.userid_types.items())
            )
        chatid_conclusion = (
            f"缺失 {self.chatid_missing} 条 / 共 {self.sequence} 条"
            if self.sequence
            else "未观测到消息"
        )
        msgid_conclusion = (
            f"重复 msgid {len(set(self.duplicate_msgids))} 个；"
            f"同内容换新 msgid {self.same_content_new_msgid} 次"
            if self.sequence
            else "未观测到消息"
        )
        summary = {
            "探针": "P1 长连接四元组",
            "开始时间": self.started_at,
            "结束时间": datetime.now().isoformat(timespec="seconds"),
            "机器人bot_id(打码)": f"{self.bot_id[:4]}***{self.bot_id[-2:]}"
            if len(self.bot_id) > 6
            else "***",
            "连接": self.connection,
            "消息条数": self.sequence,
            "chattype分布": self.chattype_count,
            "chatid情况": chatid_conclusion,
            "userid形态": userid_conclusion,
            "msgid稳定性": msgid_conclusion,
            "事件条数": len(self.events),
            "原始帧文件": str(self.raw_path.name),
            "四元组明细": self.messages,
        }
        write_json(self.summary_path, summary)

        print("=" * 72, flush=True)
        print("P1 结束，结论（把下面几行抄进《结果记录表.md》P1 表）：", flush=True)
        print(f"  消息条数          : {self.sequence}", flush=True)
        print(f"  chattype 分布     : {self.chattype_count or '无'}", flush=True)
        print(f"  chatid            : {chatid_conclusion}", flush=True)
        print(f"  from.userid 形态  : {userid_conclusion}", flush=True)
        print(f"  msgid 稳定性      : {msgid_conclusion}", flush=True)
        print(f"  连接/断开/重连    : {len(self.connection['connected_at'])} / "
              f"{len(self.connection['disconnected'])} / {self.connection['reconnect_count']}",
              flush=True)
        print(f"  原始帧 JSON       : {self.raw_path}", flush=True)
        print(f"  汇总 JSON         : {self.summary_path}", flush=True)
        if not self.connection["authenticated_at"]:
            print("  ⚠ 本次从未认证成功：以上 0 条不代表字段缺失，先解决凭据/网络再重跑。", flush=True)
        print("=" * 72, flush=True)

    # -- 主流程 ------------------------------------------------------------ #
    async def run(self, duration: int) -> None:
        log("正在建立长连接……（只连测试机器人）")
        try:
            await self.client.connect()
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 连接失败：{exc}")
            print("       常见原因：bot_id/secret 不对、网络出不去 wss、机器人被停用。")
            self.finalize()
            return

        stop = self.stop
        loop = asyncio.get_running_loop()
        for sig in (getattr(os, "SIGINT", None), getattr(os, "SIGTERM", None)):
            if sig is None:
                continue
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):
                pass  # Windows 下 ProactorEventLoop 不支持，靠 KeyboardInterrupt

        if duration > 0:
            log(f"采集 {duration} 秒后自动结束（也可按 Ctrl+C 提前结束）")
        else:
            log("持续采集，按 Ctrl+C 结束")

        try:
            if duration > 0:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=duration)
                except asyncio.TimeoutError:
                    pass
            else:
                await stop.wait()
        finally:
            log("正在断开连接……")
            try:
                self.client.disconnect()
            except Exception as exc:  # noqa: BLE001
                log(f"[警告] 断开时出错（忽略）：{exc}")
            await asyncio.sleep(0.5)
            self.finalize()


def main() -> int:
    parser = argparse.ArgumentParser(description="P1 长连接四元组探针")
    parser.add_argument(
        "--duration",
        type=int,
        default=900,
        help="采集秒数，0 表示一直等到 Ctrl+C（默认 900）",
    )
    parser.add_argument("--verbose", action="store_true", help="打印 SDK debug 日志")
    args = parser.parse_args()

    _cfg, bot_id, secret = load_config()
    register_secret(secret)

    print("=" * 72)
    print("P1 长连接四元组探针")
    print("只连测试机器人；新连接会踢掉同机器人的旧连接。")
    print("=" * 72)

    probe = FieldsProbe(bot_id=bot_id, secret=secret, verbose=args.verbose)
    try:
        asyncio.run(probe.run(args.duration))
    except KeyboardInterrupt:
        print("\n[中断] 收到 Ctrl+C，正在收尾……")
        probe.finalize()
    return 0


if __name__ == "__main__":
    sys.exit(main())
