#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
P2 被动回复窗口计时探针
=======================

目标：测出「收到消息后，最晚隔多久还能被动回复」，以及「回复里带文件」能不能成功。

做法：
  1. 用官方 SDK 建立长连接（只连测试机器人）。
  2. 延迟阶梯默认 1,2,5,10,20,30,45,60,90,120,180,240,300 秒。
     每测一档，需要你在企微里发一条消息作为触发；脚本睡觉 N 秒后再回复这一条。
  3. 记录：目标延迟 / 实际秒数 / 成功或失败 / errcode / errmsg。
  4. 全部测完后给出「最大成功延迟」和「最小失败延迟」，即失败临界点。
  5. 文件模式单独测：先跑 p4_upload_media.py 拿到 media_id，再
     python p2_reply_window.py --mode file --media-id 你的media_id

为什么一档要一条消息：
  被动回复的时限是绑在「这一条消息的 req_id」上的。同一条消息只能测一个延迟，
  所以 13 档就要 13 条触发消息；脚本会提示当前测第几档。

退避要求（脚本已内置）：
  - 相邻两次发送至少间隔 1.2 秒，绝不在同一秒内连发；
  - 每档之间冷却 --cooldown 秒（默认 5 秒）；
  - 某档失败后，下一档冷却时间翻倍（5→10→20→40→60 秒封顶）。

只连测试机器人：长连接是单实例通道，新连接会踢掉旧连接。

用法：
  python p2_reply_window.py                      # 按默认阶梯测
  python p2_reply_window.py --delays 1,2,5,10    # 只测前几档（先小范围摸底）
  python p2_reply_window.py --mode file --media-id 3-xxxx
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    from aibot import WSClient, WSClientOptions, generate_req_id
except ImportError:
    print("[错误] 未安装官方 SDK wecom-aibot-python-sdk。")
    print("       请先执行：pip install -r requirements.txt")
    sys.exit(2)


RESULTS_DIR = Path(__file__).resolve().parent / "results"
DEFAULT_LADDER = [1, 2, 5, 10, 20, 30, 45, 60, 90, 120, 180, 240, 300]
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
    """从 SDK 抛出的异常文本里抠 errcode / errmsg。"""
    text = str(exc)
    match = re.search(r"errcode=(-?\d+)", text)
    errcode = match.group(1) if match else ""
    msg_match = re.search(r"errmsg=([^,\)]*)", text)
    errmsg = msg_match.group(1).strip() if msg_match else text
    return errcode, errmsg


class ReplyWindowProbe:
    def __init__(self, args, bot_id: str, secret: str) -> None:
        self.args = args
        self.client = WSClient(
            WSClientOptions(
                bot_id=bot_id, secret=secret, logger=ProbeLogger(args.verbose)
            )
        )
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = "file" if args.mode == "file" else "delay"
        self.csv_path = RESULTS_DIR / f"p2_{suffix}_results_{stamp}.csv"
        self.summary_path = RESULTS_DIR / f"p2_{suffix}_summary_{stamp}.json"

        self.delays = self._parse_delays(args.delays)
        self.rows: list[dict] = []
        self.index = 0
        self.busy = False
        self.fail_streak = 0
        self.last_send_at = 0.0
        self.file_index = 0
        self.stop = asyncio.Event()
        self._finalized = False
        self.authenticated = False
        self.client.on("authenticated", self._on_authenticated)
        self.client.on("disconnected", self._on_disconnected)
        self.client.on("error", self._on_error)
        self.client.on("message", self._on_message)
        self._init_csv()

    # -- 准备 -------------------------------------------------------------- #
    @staticmethod
    def _parse_delays(raw: str) -> list[int]:
        if not raw:
            return list(DEFAULT_LADDER)
        values: list[int] = []
        for part in raw.replace("，", ",").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                value = int(float(part))
            except ValueError:
                print(f"[错误] --delays 里有无法解析的值：{part}")
                sys.exit(2)
            if value <= 0 or value > 1800:
                print(f"[错误] 延迟必须在 1~1800 秒之间：{value}")
                sys.exit(2)
            values.append(value)
        if not values:
            print("[错误] --delays 为空")
            sys.exit(2)
        return values

    def _init_csv(self) -> None:
        header = [
            "序号",
            "目标延迟秒",
            "实际秒数",
            "结果",
            "失败类型",
            "errcode",
            "errmsg",
            "触发msgid",
            "chattype",
            "发送时刻",
            "客户端是否可见(手填)",
        ]
        # utf-8-sig 让 Excel 直接打开不乱码
        with self.csv_path.open("w", newline="", encoding="utf-8-sig") as fp:
            csv.writer(fp).writerow(header)

    def _append_csv(self, row: dict) -> None:
        with self.csv_path.open("a", newline="", encoding="utf-8-sig") as fp:
            csv.writer(fp).writerow([row.get(key, "") for key in row["_header"]])

    # -- 事件 -------------------------------------------------------------- #
    def _on_authenticated(self) -> None:
        self.authenticated = True
        log("认证成功，可以开始测试。")
        if self.args.mode == "file":
            log(f"文件模式：收到触发消息后等 {self.args.file_delay} 秒，再回一条文件消息")
            log("请在企业微信里发 1 条消息作为触发。")
        else:
            log(f"共 {len(self.delays)} 档延迟，请按提示逐条发消息。")
            log("每一档只发一条；等脚本说『可以下一条』再发下一条。")

    def _on_disconnected(self, reason: str) -> None:
        log(f"连接断开：{reason}（SDK 会自动重连；若一直失败请检查是否被别处顶掉）")

    def _on_error(self, exc: Exception) -> None:
        text = str(exc)
        log(f"[错误] SDK 报错：{redact(text)}")
        if "Authentication failed" in text:
            log("       → 凭据不对或机器人已停用（853000 = invalid bot_id or secret），测试终止。")
            self.stop.set()

    def _on_message(self, frame: dict) -> None:
        body = frame.get("body") or {}
        if not body.get("msgtype"):
            return
        if self.busy:
            log("收到新消息，但上一档还没测完，本条忽略（请等提示后再发）。")
            return
        if self.args.mode == "delay" and self.index >= len(self.delays):
            log("所有延迟档位已测完，忽略这条消息。")
            return
        self.busy = True
        asyncio.ensure_future(self._run_one(frame, body))

    # -- 测试 -------------------------------------------------------------- #
    async def _run_one(self, frame: dict, body: dict) -> None:
        received_at = time.monotonic()
        if self.args.mode == "file":
            delay = self.args.file_delay
            seq = self.file_index + 1
            self.file_index += 1
            label = f"文件档（{delay} 秒）"
        else:
            delay = self.delays[self.index]
            seq = self.index + 1
            label = f"第 {seq}/{len(self.delays)} 档，目标 {delay} 秒"
            self.index += 1

        msgid = str(body.get("msgid") or "")
        chattype = str(body.get("chattype") or "")
        log(f"{label}：已收到触发消息（msgid={msgid or '空'}），开始等待 {delay} 秒……")

        await asyncio.sleep(delay)

        # 发送间隔保护：绝不在同一秒内连发
        gap = time.monotonic() - self.last_send_at
        if gap < 1.2:
            await asyncio.sleep(1.2 - gap)

        elapsed = round(time.monotonic() - received_at, 1)
        result = "成功"
        fail_type = ""
        errcode = ""
        errmsg = ""
        sent_at = datetime.now().isoformat(timespec="seconds")

        try:
            if self.args.mode == "file":
                ack = await self.client.reply(
                    frame,
                    {"msgtype": "file", "file": {"media_id": self.args.media_id}},
                )
            else:
                ack = await self.client.reply_stream(
                    frame,
                    generate_req_id("stream"),
                    f"[P2 测试] 延迟 {delay} 秒回复，实际 {elapsed} 秒。",
                    True,
                )
            self.last_send_at = time.monotonic()
            ack_code = ack.get("errcode", 0) if isinstance(ack, dict) else 0
            if ack_code not in (0, None):
                result = "失败"
                fail_type = "回执错误"
                errcode = str(ack_code)
                errmsg = str(ack.get("errmsg", ""))
        except TimeoutError as exc:
            result = "失败"
            fail_type = "回执超时(5秒)"
            errcode, errmsg = parse_errcode(exc)
            self.last_send_at = time.monotonic()
        except Exception as exc:  # noqa: BLE001
            result = "失败"
            fail_type = "发送异常"
            errcode, errmsg = parse_errcode(exc)
            self.last_send_at = time.monotonic()

        row = {
            "_header": [
                "序号",
                "目标延迟秒",
                "实际秒数",
                "结果",
                "失败类型",
                "errcode",
                "errmsg",
                "触发msgid",
                "chattype",
                "发送时刻",
                "客户端是否可见(手填)",
            ],
            "序号": seq,
            "目标延迟秒": delay,
            "实际秒数": elapsed,
            "结果": result,
            "失败类型": fail_type,
            "errcode": errcode,
            "errmsg": redact(errmsg)[:120],
            "触发msgid": msgid,
            "chattype": chattype,
            "发送时刻": sent_at,
            "客户端是否可见(手填)": "",
        }
        self.rows.append(row)
        self._append_csv(row)

        mark = "✅" if result == "成功" else "❌"
        log(
            f"{mark} {label} → {result}"
            + (f"（{fail_type}，errcode={errcode or '-'}，{row['errmsg']}）" if result == "失败" else "")
            + f"，实际 {elapsed} 秒"
        )
        if result == "成功":
            log("   请到企微里确认这条回复是否真的出现在会话里（记录表『客户端是否可见』列）。")

        # 冷却 + 失败退避
        cooldown = self.args.cooldown
        if result == "失败":
            self.fail_streak += 1
            cooldown = min(60, self.args.cooldown * (2 ** self.fail_streak))
        else:
            self.fail_streak = 0

        if self.args.mode == "file":
            log(f"文件模式测试完成，冷却 {cooldown} 秒后输出结论。")
            await asyncio.sleep(cooldown)
            self.busy = False
            self.stop.set()
            return

        if self.index >= len(self.delays):
            log(f"全部档位测完，冷却 {cooldown} 秒后输出结论。")
            await asyncio.sleep(cooldown)
            self.busy = False
            self.stop.set()
            return

        log(f"冷却 {cooldown} 秒后可以发下一条（下一档目标 {self.delays[self.index]} 秒）。")
        await asyncio.sleep(cooldown)
        self.busy = False
        log("▶ 可以发下一条了。")

    # -- 汇总 -------------------------------------------------------------- #
    def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        print("=" * 78, flush=True)
        print("P2 结果表（把这张表抄进《结果记录表.md》P2 表）：", flush=True)
        print(
            f"{'序号':<4}{'目标秒':<8}{'实际秒':<8}{'结果':<6}{'失败类型':<14}{'errcode':<10}",
            flush=True,
        )
        for row in self.rows:
            print(
                f"{row['序号']:<4}{row['目标延迟秒']:<8}{row['实际秒数']:<8}"
                f"{row['结果']:<6}{row['失败类型']:<14}{row['errcode']:<10}",
                flush=True,
            )
        print("-" * 78, flush=True)

        ok = [r["目标延迟秒"] for r in self.rows if r["结果"] == "成功"]
        bad = [r["目标延迟秒"] for r in self.rows if r["结果"] == "失败"]
        if ok and bad:
            conclusion = (
                f"最大成功延迟 {max(ok)} 秒；最小失败延迟 {min(bad)} 秒；"
                f"临界点在 {max(ok)}~{min(bad)} 秒之间"
            )
        elif ok:
            conclusion = f"已测档位全部成功，窗口 ≥ {max(ok)} 秒（未观测到失败）"
        elif bad:
            conclusion = f"已测档位全部失败，最小失败延迟 {min(bad)} 秒"
        else:
            conclusion = "没有产生任何结果（是不是没发触发消息？）"
        if not self.authenticated:
            conclusion = "从未认证成功（凭据/网络问题），本次没有有效结果，不是窗口问题"
        if not self.rows and self.authenticated:
            conclusion = "已认证但没有触发消息，本次没有有效结果"

        print(f"结论：{conclusion}", flush=True)
        print(f"CSV：{self.csv_path}", flush=True)

        summary = {
            "探针": "P2 被动回复窗口",
            "模式": self.args.mode,
            "时间": datetime.now().isoformat(timespec="seconds"),
            "结论": conclusion,
            "明细": self.rows,
            "csv": self.csv_path.name,
        }
        self.summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"汇总 JSON：{self.summary_path}", flush=True)
        print("=" * 78, flush=True)

    # -- 主流程 ------------------------------------------------------------ #
    async def run(self) -> None:
        log("正在建立长连接……")
        try:
            await self.client.connect()
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 连接失败：{exc}")
            print("       检查 bot_id/secret、网络能否访问 wss://openws.work.weixin.qq.com")
            return

        if self.args.mode == "file":
            log("等待 1 条触发消息（用于测试『回复里带文件』）……")
        else:
            log(f"等待第 1 条触发消息（目标延迟 {self.delays[0]} 秒）……")

        # 给整个测试一个总上限，避免无人值守一直挂着
        timeout = self.args.max_seconds
        try:
            if timeout > 0:
                await asyncio.wait_for(self.stop.wait(), timeout=timeout)
            else:
                await self.stop.wait()
        except asyncio.TimeoutError:
            log(f"到达总时限 {timeout} 秒，提前结束。")
        finally:
            try:
                self.client.disconnect()
            except Exception as exc:  # noqa: BLE001
                log(f"[警告] 断开时出错（忽略）：{exc}")
            await asyncio.sleep(0.3)
            self.finalize()


def main() -> int:
    parser = argparse.ArgumentParser(description="P2 被动回复窗口计时探针")
    parser.add_argument("--mode", choices=["delay", "file"], default="delay")
    parser.add_argument("--delays", default="", help="自定义延迟阶梯，逗号分隔，单位秒")
    parser.add_argument("--cooldown", type=int, default=5, help="每档之间的冷却秒数")
    parser.add_argument("--media-id", default="", help="文件模式必填，来自 p4 的 media_id")
    parser.add_argument("--file-delay", type=int, default=5, help="文件模式的延迟秒数")
    parser.add_argument(
        "--max-seconds", type=int, default=3600, help="整个测试的总时限，0 表示不限"
    )
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    if args.mode == "file" and not args.media_id:
        print("[错误] 文件模式必须提供 --media-id。")
        print("       先跑：python p4_upload_media.py --pdf 你的测试文件.pdf")
        print("       拿到 media_id 后再：python p2_reply_window.py --mode file --media-id ...")
        return 2

    _cfg, bot_id, secret = load_config()
    register_secret(secret)

    print("=" * 78)
    print("P2 被动回复窗口计时探针（只连测试机器人）")
    print("注意：新连接会踢掉同一机器人的旧连接；测试期间请不要重启别的机器人进程。")
    print("=" * 78)

    probe = ReplyWindowProbe(args=args, bot_id=bot_id, secret=secret)
    try:
        asyncio.run(probe.run())
    except KeyboardInterrupt:
        print("\n[中断] 收到 Ctrl+C，输出已完成的部分结果……")
        probe.finalize()
    return 0


if __name__ == "__main__":
    sys.exit(main())
