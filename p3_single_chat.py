#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P3 单聊可用性探针
=================

只回答三个问题，不做推断：
  1. 机器人能不能「收到」成员发给它的单聊（1v1）消息？
  2. 收到之后，能不能在这条单聊里「回复」？
  3. 机器人能不能「主动」给成员发起单聊消息？

两种触发方式分开记录：
  A. 成员主动发起：你在企业微信里点开机器人会话，发一条消息 → 脚本观察。
  B. 尝试主动发：脚本调用 send_message(userid) 主动推送 → 看接口返回与客户端是否收到。
     注意：接口返回 errcode=0 只代表服务端收下了，是否真的出现在成员会话里
     必须由人眼确认，并填进记录表。

用法：
  python p3_single_chat.py                      # 只测 A：等成员发单聊消息
  python p3_single_chat.py --mode both --userid zhangsan
  python p3_single_chat.py --mode active --userid zhangsan --duration 60
  python p3_single_chat.py --keep               # 测完不退出，继续观察

判定口径（脚本只按观测结果写，不按文档猜）：
  - 没观测到单聊消息时，结论写「未观测到」，不写「不支持」；
  - 回复接口返回 errcode=0 才记「接口成功」，客户端是否可见仍要人工填。
"""

from __future__ import annotations

import argparse
import asyncio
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
SECRET_VALUES: list[str] = []


def log(message: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)


def register_secret(value: str) -> None:
    if value and value not in SECRET_VALUES:
        SECRET_VALUES.append(value)


def redact(text: str) -> str:
    out = str(text)
    for secret in SECRET_VALUES:
        out = out.replace(secret, "***REDACTED***")
    return out


class ProbeLogger:
    def __init__(self, verbose: bool = False) -> None:
        self.verbose = verbose

    def _emit(self, level: str, message: str, args) -> None:
        text = " ".join(str(x) for x in (message,) + args) if args else str(message)
        print(f"[SDK {level}] {redact(text)}", flush=True)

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


class SingleChatProbe:
    def __init__(self, args, bot_id: str, secret: str) -> None:
        self.args = args
        self.client = WSClient(
            WSClientOptions(
                bot_id=bot_id, secret=secret, logger=ProbeLogger(args.verbose)
            )
        )
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.result_path = RESULTS_DIR / f"p3_single_chat_{stamp}.json"

        self.result: dict = {
            "探针": "P3 单聊可用性",
            "开始时间": datetime.now().isoformat(timespec="seconds"),
            "触发方式A_成员主动发起": {
                "收到单聊消息": "未观测到",
                "单聊内回复": "未测试",
                "errcode": "",
                "errmsg": "",
                "证据": [],
            },
            "触发方式B_机器人主动发起": {
                "调用结果": "未测试",
                "errcode": "",
                "errmsg": "",
                "客户端是否可见(手填)": "",
            },
            "顺带观测": {
                "群聊消息条数": 0,
                "单聊消息条数": 0,
                "enter_chat事件": [],
                "单聊消息里chatid是否为空": "",
            },
        }
        self.stop = asyncio.Event()
        self.replied_msgids: set[str] = set()
        self._finalized = False
        self.authenticated = False
        self.client.on("authenticated", self._on_authenticated)
        self.client.on("disconnected", self._on_disconnected)
        self.client.on("error", self._on_error)
        self.client.on("message", self._on_message)
        self.client.on("event", self._on_event)

    # -- 事件 -------------------------------------------------------------- #
    def _on_authenticated(self) -> None:
        self.authenticated = True
        log("认证成功。")
        if self.args.mode in ("active", "both"):
            asyncio.ensure_future(self._try_active_send())
        if self.args.mode in ("recv", "both"):
            log("A 组测试：请在企业微信里打开机器人会话，直接发一条单聊消息（不要发群里）。")
        if self.args.mode == "active":
            log("B 组测试：已尝试主动发送，请到企微确认是否收到。")

    def _on_disconnected(self, reason: str) -> None:
        log(f"连接断开：{reason}")

    def _on_error(self, exc: Exception) -> None:
        text = str(exc)
        log(f"[错误] SDK 报错：{redact(text)}")
        if "Authentication failed" in text:
            log("       → 凭据不对或机器人已停用（853000），测试终止。")
            self.stop.set()

    async def _try_active_send(self) -> None:
        await asyncio.sleep(1.0)
        userid = self.args.userid
        log(f"B 组测试：尝试主动给 userid={userid} 发单聊消息（chatid 按官方说明填 userid）……")
        record = self.result["触发方式B_机器人主动发起"]
        try:
            ack = await self.client.send_message(
                userid,
                {
                    "msgtype": "markdown",
                    "markdown": {
                        "content": "【P3 测试】机器人主动发起的单聊消息。看到这条请回复『收到』。"
                    },
                },
            )
            code = ack.get("errcode", 0) if isinstance(ack, dict) else 0
            record["errcode"] = str(code)
            record["errmsg"] = str(ack.get("errmsg", "")) if isinstance(ack, dict) else ""
            if code in (0, None):
                record["调用结果"] = "接口成功(errcode=0)"
                log("B 组：接口返回成功。注意这只是服务端收下，客户端是否可见要人眼确认。")
            else:
                record["调用结果"] = "接口失败"
                log(f"B 组：接口失败 errcode={code} errmsg={record['errmsg']}")
        except Exception as exc:  # noqa: BLE001
            code, msg = parse_errcode(exc)
            record["调用结果"] = "调用异常"
            record["errcode"] = code
            record["errmsg"] = redact(msg)
            log(f"B 组：调用异常 errcode={code or '-'} {redact(msg)}")

        if self.args.mode == "active":
            log("B 组测试结束，10 秒后输出结论（可去企微看一眼）。")
            await asyncio.sleep(10)
            self.stop.set()

    def _on_event(self, frame: dict) -> None:
        body = frame.get("body") or {}
        event = body.get("event") or {}
        event_type = event.get("eventtype") if isinstance(event, dict) else None
        if event_type == "enter_chat":
            self.result["顺带观测"]["enter_chat事件"].append(
                {
                    "时间": datetime.now().isoformat(timespec="seconds"),
                    "body": body,
                }
            )
            log("观测到 enter_chat（成员进入机器人单聊会话）——这是单聊存在的间接证据，仍需实测收发。")

    def _on_message(self, frame: dict) -> None:
        body = frame.get("body") or {}
        if not body.get("msgtype"):
            return
        chattype = str(body.get("chattype") or "缺失")
        chatid = str(body.get("chatid") or "")
        from_user = str((body.get("from") or {}).get("userid") or "")
        msgid = str(body.get("msgid") or "")

        if chattype == "group":
            self.result["顺带观测"]["群聊消息条数"] += 1
            log(f"收到群聊消息（chatid={chatid}），本探针只统计单聊，忽略。")
            return

        if chattype != "single":
            log(f"收到未知 chattype={chattype} 的消息，已记录但不判定。")
            return

        observed = self.result["顺带观测"]
        observed["单聊消息条数"] += 1
        observed["单聊消息里chatid是否为空"] = "是（空）" if not chatid else "否（有值）"
        record = self.result["触发方式A_成员主动发起"]
        record["收到单聊消息"] = "是"
        record["证据"].append(
            {
                "时间": datetime.now().isoformat(timespec="seconds"),
                "chattype": chattype,
                "chatid": chatid,
                "from.userid": from_user,
                "msgid": msgid,
            }
        )
        log(f"✅ 收到单聊消息：from.userid={from_user} chatid={chatid or '(空)'} msgid={msgid}")

        if msgid in self.replied_msgids:
            return
        self.replied_msgids.add(msgid)
        asyncio.ensure_future(self._reply_single(frame, record))

    async def _reply_single(self, frame: dict, record: dict) -> None:
        log("正在这条单聊里回复……")
        try:
            ack = await self.client.reply_stream(
                frame,
                generate_req_id("stream"),
                "【P3 测试】我在单聊里回复成功了。",
                True,
            )
            code = ack.get("errcode", 0) if isinstance(ack, dict) else 0
            if code in (0, None):
                record["单聊内回复"] = "接口成功(errcode=0)"
                log("✅ 单聊回复接口返回成功（客户端是否可见请人眼确认并填表）")
            else:
                record["单聊内回复"] = "接口失败"
                record["errcode"] = str(code)
                record["errmsg"] = str(ack.get("errmsg", ""))
                log(f"❌ 单聊回复失败 errcode={code} {record['errmsg']}")
        except Exception as exc:  # noqa: BLE001
            code, msg = parse_errcode(exc)
            record["单聊内回复"] = "调用异常"
            record["errcode"] = code
            record["errmsg"] = redact(msg)
            log(f"❌ 单聊回复异常 errcode={code or '-'} {redact(msg)}")

        if self.args.mode == "recv" and not self.args.keep:
            log("单聊收+回测试完成，5 秒后输出结论。")
            await asyncio.sleep(5)
            self.stop.set()

    # -- 汇总 -------------------------------------------------------------- #
    def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True

        a = self.result["触发方式A_成员主动发起"]
        b = self.result["触发方式B_机器人主动发起"]
        observed = self.result["顺带观测"]

        receive = "是（已收到 chattype=single）" if a["收到单聊消息"] == "是" else "未观测到"
        if a["单聊内回复"].startswith("接口成功"):
            reply = "接口成功（客户端可见性待人工确认）"
        elif a["单聊内回复"] == "未测试":
            reply = "未测试（没有收到单聊消息）"
        else:
            reply = f"失败（errcode={a['errcode'] or '-'}，{a['errmsg'] or '-'}）"

        active = b["调用结果"]
        if active == "接口成功(errcode=0)":
            active_text = "接口成功（客户端可见性待人工确认）"
        elif active == "未测试":
            active_text = "未测试"
        else:
            active_text = f"{active}（errcode={b['errcode'] or '-'}，{b['errmsg'] or '-'}）"

        if a["收到单聊消息"] == "是" and a["单聊内回复"].startswith("接口成功"):
            conclusion = "支持单聊（收 + 回均成功；主动发起见 B 组）"
        elif a["收到单聊消息"] == "是":
            conclusion = "部分支持：能收到单聊，但回复失败"
        elif observed["enter_chat事件"]:
            conclusion = "未观测到单聊消息（只看到进入会话事件）→ 无法判定，请补测"
        else:
            conclusion = "未观测到单聊消息 → 本探针无法判定，不要写成『不支持』"
        if b["调用结果"] not in ("未测试", "接口成功(errcode=0)") and a["收到单聊消息"] != "是":
            conclusion += (
                f"；主动发送也失败（errcode={b['errcode'] or '-'}）——"
                "若错误文案明确是不支持/无权限，才记『不支持』，否则记『未验证』"
            )
        if not self.authenticated:
            conclusion = "从未认证成功（凭据/网络问题），本次无法判定单聊，不能记成『不支持』"

        self.result["结束时间"] = datetime.now().isoformat(timespec="seconds")
        self.result["结论"] = conclusion
        self.result_path.write_text(
            json.dumps(self.result, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        print("=" * 78, flush=True)
        print("P3 结论（抄进《结果记录表.md》P3 表）：", flush=True)
        print(f"  A 能否收到单聊消息 : {receive}", flush=True)
        print(f"  A 能否在单聊里回复 : {reply}", flush=True)
        print(f"  B 能否主动发起单聊 : {active_text}", flush=True)
        print(f"  单聊/群聊消息条数  : {observed['单聊消息条数']} / {observed['群聊消息条数']}", flush=True)
        print(f"  enter_chat 事件    : {len(observed['enter_chat事件'])} 次", flush=True)
        print(f"  综合结论           : {conclusion}", flush=True)
        print(f"  结果 JSON          : {self.result_path}", flush=True)
        print("  提醒：接口 errcode=0 不等于成员真的看到了，客户端可见性请人工确认后填表。")
        print("=" * 78, flush=True)

    # -- 主流程 ------------------------------------------------------------ #
    async def run(self) -> None:
        log("正在建立长连接……")
        try:
            await self.client.connect()
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 连接失败：{exc}")
            return

        try:
            await asyncio.wait_for(self.stop.wait(), timeout=self.args.duration)
        except asyncio.TimeoutError:
            log(f"到达时限 {self.args.duration} 秒，输出结论。")
        finally:
            try:
                self.client.disconnect()
            except Exception as exc:  # noqa: BLE001
                log(f"[警告] 断开时出错（忽略）：{exc}")
            await asyncio.sleep(0.3)
            self.finalize()


def main() -> int:
    parser = argparse.ArgumentParser(description="P3 单聊可用性探针")
    parser.add_argument("--mode", choices=["recv", "active", "both"], default="recv")
    parser.add_argument("--userid", default="", help="主动发起时的目标成员 userid")
    parser.add_argument("--duration", type=int, default=600, help="最长等待秒数")
    parser.add_argument("--keep", action="store_true", help="测完不退出，继续观察")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if args.mode in ("active", "both") and not args.userid:
        print("[错误] --mode active/both 必须提供 --userid。")
        print("       用企微后台能看到的那种 userid；不确定就先跑 p1_fields_probe.py 观察。")
        return 2

    _cfg, bot_id, secret = load_config()
    register_secret(secret)

    print("=" * 78)
    print("P3 单聊可用性探针（只连测试机器人）")
    print("新连接会踢掉同一机器人的旧连接。")
    print("=" * 78)

    probe = SingleChatProbe(args=args, bot_id=bot_id, secret=secret)
    try:
        asyncio.run(probe.run())
    except KeyboardInterrupt:
        print("\n[中断] 收到 Ctrl+C，输出已有结果……")
        probe.finalize()
    return 0


if __name__ == "__main__":
    sys.exit(main())
