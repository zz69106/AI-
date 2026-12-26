from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langbot_plugin.api.definition.components.tool.tool import Tool
from langbot_plugin.api.entities.builtin.provider import session as provider_session

# 只允许发送这些目录下的文件，防止被诱导发任意系统文件
_ALLOWED_ROOTS = [
    r"<INSTALL_ROOT>\invoice-workspace",
    r"<INSTALL_ROOT>\invoice-files",
]
# pdf/ofd 是发票文件；png/jpg 用于开票认证二维码
_ALLOWED_SUFFIX = {".pdf", ".ofd", ".png", ".jpg", ".jpeg"}
_MAX_BYTES = 20 * 1024 * 1024


def _is_allowed(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except Exception:
        return False
    for root in _ALLOWED_ROOTS:
        try:
            resolved.relative_to(Path(root).resolve())
            return True
        except Exception:
            continue
    return False


class SendInvoiceFileTool(Tool):
    """登记一个待发送的文件。

    本工具不会立刻发送，而是把文件登记到本轮回复的附件队列；
    EventListener 会在同一条回复里把 File / Image 组件追加上去。

    为什么不在这里直接发：企微智能机器人不支持主动推送
    （send_message 一律 500），只能借被动回复通道把文件带出去。
    """

    async def call(
        self,
        params: dict[str, Any],
        session: provider_session.Session,
        query_id: int,
    ) -> str:
        raw = str(params.get("file_path", "") or "").strip().strip('"').strip("'")
        caption = str(params.get("caption", "") or "").strip()

        if not raw:
            return json.dumps({"ok": False, "error": "file_path 不能为空"}, ensure_ascii=False)

        p = Path(raw)
        if not p.is_absolute():
            return json.dumps({"ok": False, "error": f"必须是绝对路径：{raw}"}, ensure_ascii=False)
        if not p.exists() or not p.is_file():
            return json.dumps({"ok": False, "error": f"文件不存在：{raw}"}, ensure_ascii=False)
        if p.suffix.lower() not in _ALLOWED_SUFFIX:
            return json.dumps(
                {"ok": False, "error": f"只允许发送 PDF/OFD/PNG/JPG，收到 {p.suffix}"},
                ensure_ascii=False,
            )
        if not _is_allowed(p):
            return json.dumps(
                {"ok": False, "error": "该路径不在允许的发票目录内，拒绝发送"},
                ensure_ascii=False,
            )

        size = p.stat().st_size
        if size <= 0:
            return json.dumps({"ok": False, "error": "文件为空"}, ensure_ascii=False)
        if size > _MAX_BYTES:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"文件过大（{size / 1024 / 1024:.1f} MB），上限 {_MAX_BYTES // 1024 // 1024} MB",
                },
                ensure_ascii=False,
            )

        plugin = self.plugin
        plugin.enqueue(session.launcher_type, session.launcher_id, str(p), caption)

        return json.dumps(
            {
                "ok": True,
                "queued": True,
                "file": p.name,
                "size_bytes": size,
                "note": "文件已加入本轮回复的附件队列，会在同一条回复里发出。"
                        "回复文字里不要写本地路径，简单说一句即可。",
            },
            ensure_ascii=False,
        )
