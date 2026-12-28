"""文件回传单测的公共假件（不属于被测代码）。

- ``FakeUploadFrames``：模拟 WebSocket 三步回执，可脚本化异常/错误码；
- ``FileReplyClient``：模拟 SDK 的 ``reply(frame, body)``（被动回复）。
"""

from __future__ import annotations

from typing import Any, Mapping


class FakeUploadFrames:
    """按调用顺序回放脚本；脚本用完后走默认成功回执。"""

    def __init__(
        self,
        outcomes: list[Any] | None = None,
        *,
        upload_id: str = "upload-1",
        media_id: str = "media-1",
        finish_body: Mapping[str, Any] | None = None,
    ) -> None:
        self.outcomes = list(outcomes or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.upload_id = upload_id
        self.media_id = media_id
        self.finish_body = dict(finish_body or {})

    async def send_upload_frame(
        self, cmd: str, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        self.calls.append((cmd, dict(body)))
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        if cmd == "aibot_upload_media_init":
            return {"errcode": 0, "body": {"upload_id": self.upload_id}}
        if cmd == "aibot_upload_media_finish":
            return {
                "errcode": 0,
                "body": {
                    "media_id": self.media_id,
                    "type": "file",
                    "created_at": "2026-12-27T00:00:00+00:00",
                    **self.finish_body,
                },
            }
        return {"errcode": 0}

    def count(self, cmd: str) -> int:
        return sum(1 for name, _ in self.calls if name == cmd)


class FileReplyClient:
    """只实现文件被动回复所需的最小客户端。"""

    def __init__(self, *, fail_with: BaseException | None = None) -> None:
        self.file_replies: list[Mapping[str, Any]] = []
        self.fail_with = fail_with

    async def reply(
        self,
        frame: Mapping[str, Any],
        body: Mapping[str, Any],
        cmd: str | None = None,
    ) -> Mapping[str, Any]:
        if self.fail_with is not None:
            raise self.fail_with
        self.file_replies.append({"frame": frame, "body": dict(body), "cmd": cmd})
        return {"errcode": 0}
