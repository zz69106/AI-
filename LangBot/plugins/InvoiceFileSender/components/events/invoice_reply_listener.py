from __future__ import annotations

import base64
from pathlib import Path

import langbot_plugin.api.entities.builtin.platform.message as platform_message
from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import context, events

# 允许发送的文件类型：
#   pdf/ofd —— 发票文件
#   png/jpg —— 开票认证二维码
_ALLOWED_SUFFIX = {".pdf", ".ofd", ".png", ".jpg", ".jpeg"}
_MAX_BYTES = 20 * 1024 * 1024


def _log(msg: str) -> None:
    print(f"[InvoiceFileSender.listener] {msg}", flush=True)


class InvoiceReplyListener(EventListener):
    """把本轮登记的文件，塞进最终要发出的那条回复消息链。

    踩过的坑，逐条记下：
    1. handler 必须在 initialize() 里用 @self.handler(...) 注册。
    2. reply_message_chain 必须赋 MessageChain 对象，不能赋 list。
    3. 一次请求里会出现两次 finish_reason='stop'：
       第一次是「正在调用工具…」提示（funcs_called 非空），
       第二次才是真正的最终回复（funcs_called 为空）。
       必须只认第二次，否则文件会挂在提示消息上被后续回复顶掉。
    4. 插件进程拿不到 event.query（BaseEventModel 里它标了 exclude=True），
       所以只能走 reply_message_chain，配合关闭流式输出才能发出媒体。
    """

    async def initialize(self) -> None:
        await super().initialize()

        @self.handler(events.NormalMessageResponded)
        async def on_normal_message_responded(event_context: context.EventContext) -> None:
            try:
                await self._handle(event_context)
            except Exception as e:
                _log(f"ERROR {type(e).__name__}: {e}")

    async def _handle(self, event_context: context.EventContext) -> None:
        event = event_context.event
        plugin = self.plugin
        if plugin is None:
            _log("no plugin")
            return

        funcs = list(getattr(event, "funcs_called", None) or [])
        finish = str(getattr(event, "finish_reason", "") or "")
        pending_count = len(getattr(plugin, "pending", []) or [])
        _log(
            f"fired finish_reason={finish!r} funcs_called={funcs} "
            f"pending={pending_count}"
        )

        # 「正在调用工具…」提示那一轮不算最终回复，队列留着
        if funcs:
            if pending_count:
                _log("skip: tool-call notice round, keep queue")
            return

        if finish and finish != "stop":
            if pending_count:
                _log("skip: not final reply yet, keep queue")
            return

        pending = plugin.take(
            getattr(event, "launcher_type", ""),
            getattr(event, "launcher_id", ""),
        )
        if not pending:
            return

        base_text = str(getattr(event, "response_text", "") or "")
        components: list[platform_message.MessageComponent] = []
        if base_text:
            components.append(platform_message.Plain(text=base_text))

        added_files = 0
        added_images = 0
        for item in pending:
            path_str = item.get("path", "")
            suffix = Path(path_str).suffix.lower() if path_str else ""

            if suffix in (".png", ".jpg", ".jpeg"):
                comp = self._build_image_component(path_str)
                if comp is None:
                    _log(f"image build failed for {path_str!r}")
                    continue
                added_images += 1
            else:
                comp = self._build_file_component(path_str)
                if comp is None:
                    _log(f"file build failed for {path_str!r}")
                    continue
                added_files += 1

            caption = (item.get("caption") or "").strip()
            if caption:
                components.append(platform_message.Plain(text=caption))
            components.append(comp)

        if added_files + added_images == 0:
            _log("no valid component built")
            return

        # 插件进程拿不到 query，直接覆盖 reply_message_chain
        try:
            event.reply_message_chain = platform_message.MessageChain(components)
            _log(
                f"attached files={added_files} images={added_images}, "
                f"chain={[c.type for c in components]}"
            )
        except Exception as e:
            _log(f"assign failed {type(e).__name__}: {e}")

    def _read_bytes(self, path_str: str) -> tuple[bytes, Path]:
        try:
            p = Path(path_str)
            if not p.is_file():
                return b"", p
            if p.suffix.lower() not in _ALLOWED_SUFFIX:
                return b"", p
            size = p.stat().st_size
            if size <= 0 or size > _MAX_BYTES:
                return b"", p
            return p.read_bytes(), p
        except Exception:
            return b"", Path(path_str)

    def _build_file_component(self, path_str: str) -> platform_message.File | None:
        blob, p = self._read_bytes(path_str)
        if not blob:
            return None
        try:
            return platform_message.File(
                name=p.name,
                size=len(blob),
                base64=base64.b64encode(blob).decode("ascii"),
            )
        except Exception:
            return None

    def _build_image_component(self, path_str: str):
        blob, p = self._read_bytes(path_str)
        if not blob:
            return None
        try:
            return platform_message.Image(
                base64=base64.b64encode(blob).decode("ascii"),
            )
        except Exception:
            return None
