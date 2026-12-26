from __future__ import annotations

import time

from langbot_plugin.api.definition.plugin import BasePlugin


class InvoiceFileSender(BasePlugin):
    """发票文件发送插件。

    企微智能机器人只支持被动回复，不能主动推送（实测 send_message 一律 500）。
    所以本插件采用「登记 + 回复时附加」的方式：

      Tool(send_invoice_file) → 把文件登记到待发队列
      EventListener(NormalMessageResponded) → 在同一轮回复里追加 File 组件

    队列刻意不按 launcher_id 精确匹配：
    Tool 拿到的 session.launcher_type 是 LauncherTypes.GROUP（"group"），
    而 EventListener 事件里的 launcher_type 可能是 "groupmember"，
    两边字符串对不上会导致永远取不到。改为「时间窗口内的待发项」，
    并保留精确匹配优先。
    """

    TTL_SECONDS = 180.0

    async def initialize(self) -> None:
        # [{"path": str, "caption": str, "ts": float, "key": str}]
        self.pending: list[dict] = []
        self.ready = True

    def session_key(self, launcher_type, launcher_id) -> str:
        t = getattr(launcher_type, "value", None) or str(launcher_type)
        return f"{t}_{launcher_id}"

    def enqueue(self, launcher_type, launcher_id, path: str, caption: str = "") -> None:
        if getattr(self, "pending", None) is None:
            self.pending = []
        key = self.session_key(launcher_type, launcher_id)
        self.pending.append({
            "path": path,
            "caption": caption,
            "ts": time.time(),
            "key": key,
        })
        print(
            f"[InvoiceFileSender] enqueue key={key} file={path} total={len(self.pending)}",
            flush=True,
        )

    def take(self, launcher_type, launcher_id) -> list[dict]:
        """取待发文件：优先精确匹配 key，取不到就取时间窗口内的全部。"""
        stored = getattr(self, "pending", None) or []
        now = time.time()

        # 清掉过期项
        fresh = [x for x in stored if now - x.get("ts", 0) <= self.TTL_SECONDS]
        key = self.session_key(launcher_type, launcher_id)

        exact = [x for x in fresh if x.get("key") == key]
        if exact:
            rest = [x for x in fresh if x.get("key") != key]
            self.pending = rest
            print(f"[InvoiceFileSender] take EXACT key={key} count={len(exact)}", flush=True)
            return exact

        # 精确匹配失败：退回时间窗口内的全部（单会话顺序处理，足够安全）
        self.pending = []
        print(
            f"[InvoiceFileSender] take FALLBACK key={key} count={len(fresh)} "
            f"keys={[x.get('key') for x in fresh]}",
            flush=True,
        )
        return fresh
