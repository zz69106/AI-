"""被动回复出口：文件消息（msgtype=file）与缺 media_id 的兜底。"""

from __future__ import annotations

import asyncio

from app.gateway.reply import Reply
from app.gateway.wecom_reply import AibotReplySink
from tests.media_support import FileReplyClient


def test_file_reply_is_sent_with_media_id():
    client = FileReplyClient()
    sink = AibotReplySink(client)
    frame = {"headers": {"req_id": "req-1"}, "body": {"msgid": "m-1"}}

    with sink.bind(frame, event_id="m-1"):
        sink.send(Reply(text="", kind="file", task_id="t-1", media_id="media-9"))
        delivered = asyncio.run(sink.flush())

    assert delivered == 1
    assert client.file_replies == [
        {
            "frame": frame,
            "body": {"msgtype": "file", "file": {"media_id": "media-9"}},
            "cmd": None,
        }
    ]


def test_file_reply_without_media_id_is_skipped():
    client = FileReplyClient()
    sink = AibotReplySink(client)

    with sink.bind({"headers": {"req_id": "r"}}, event_id="e"):
        sink.send(Reply(text="", kind="file", task_id="t", media_id=None))
        assert asyncio.run(sink.flush()) == 0

    assert client.file_replies == []


def test_file_reply_error_is_logged_not_raised():
    client = FileReplyClient(fail_with=RuntimeError("WebSocket not connected"))
    sink = AibotReplySink(client)

    with sink.bind({"headers": {"req_id": "r"}}, event_id="e"):
        sink.send(Reply(text="", kind="file", media_id="media-1"))
        assert asyncio.run(sink.flush()) == 0
