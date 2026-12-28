"""发票文件回传（A 通道）单测：缓存复用、失败入队、状态不被影响。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path

import pytest

from app.errors import AppError
from app.gateway.file_delivery import FileDeliveryService
from app.gateway.wecom_ingress import WeComAibotIngress
from app.gateway.wecom_media import CMD_FINISH, CMD_INIT, MediaUploader, UploadOptions
from app.gateway.wecom_reply import AibotReplySink
from tests.console_support import need_org_task, succeeded_task
from tests.media_support import FakeUploadFrames, FileReplyClient
from tests.skeleton_support import make_app, seed_org
from tests.wecom_support import FakeAibotClient

FRAME = {"headers": {"req_id": "req-file-1"}, "body": {"msgid": "msg-file-1"}}


def _service(app, frames, client, *, options=None):
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    uploader = MediaUploader(
        frames,
        options=options or UploadOptions(chunk_size=32),
        sleep=sleep,
    )
    service = FileDeliveryService(
        db=app.db,
        tasks=app.tasks,
        cache=app.media_cache,
        notify=app.notify,
        ledger=app.ledger,
        clock=app.clock,
        sink=AibotReplySink(client),
        archive_root=app.settings.archive_path,
        uploader=uploader,
        uploader_options=options or UploadOptions(chunk_size=32),
        logger=logging.getLogger("test.file_delivery"),
    )
    return service, sleeps


def _pending_rows(app):
    with app.db.transaction() as tx:
        return [dict(row) for row in tx.execute("SELECT * FROM pending_notify ORDER BY id")]


def _cache_rows(app):
    with app.db.transaction() as tx:
        return [dict(row) for row in tx.execute("SELECT * FROM media_cache")]


def _audits(app, task_id):
    with app.db.transaction() as tx:
        return app.ledger.audit_trail(tx, task_id)


def test_delivery_uploads_once_then_reuses_cached_media_id(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames()
    client = FileReplyClient()
    service, _ = _service(app, frames, client)

    first = asyncio.run(service.deliver_task(FRAME, task["task_id"]))
    second = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert first.status == "delivered"
    assert first.cache_hit is False
    assert second.status == "delivered"
    assert second.cache_hit is True
    assert frames.count(CMD_INIT) == 1
    assert frames.count(CMD_FINISH) == 1
    assert len(client.file_replies) == 2
    body = client.file_replies[0]["body"]
    assert body == {"msgtype": "file", "file": {"media_id": "media-1"}}

    pdf = (Path(app.settings.archive_path) / task["pdf_path"]).read_bytes()
    rows = _cache_rows(app)
    assert len(rows) == 1
    assert rows[0]["task_id"] == task["task_id"]
    assert rows[0]["pdf_sha256"] == hashlib.sha256(pdf).hexdigest()
    assert rows[0]["media_id"] == "media-1"

    outcomes = [row["outcome"] for row in _audits(app, task["task_id"]) if row["action"] == "media.deliver"]
    assert outcomes == ["ok", "ok"]
    assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"


def test_cache_miss_for_different_pdf_sha256(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames()
    client = FileReplyClient()
    service, _ = _service(app, frames, client)

    first = asyncio.run(
        service.deliver_bytes(
            FRAME,
            task_id=task["task_id"],
            data=b"%PDF-1.4 first",
            file_name="a.pdf",
            chat_id="chat-1",
            user_id="zhangsan",
        )
    )
    second = asyncio.run(
        service.deliver_bytes(
            FRAME,
            task_id=task["task_id"],
            data=b"%PDF-1.4 second",
            file_name="a.pdf",
            chat_id="chat-1",
            user_id="zhangsan",
        )
    )

    assert first.cache_hit is False and second.cache_hit is False
    assert frames.count(CMD_INIT) == 2
    assert len(_cache_rows(app)) == 2


def test_network_upload_failure_queues_pending_and_keeps_task_succeeded(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames([ConnectionError("reset")] * 3)
    client = FileReplyClient()
    service, sleeps = _service(app, frames, client)
    before = app.pipeline.task(task["task_id"])

    result = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert result.status == "queued"
    assert result.retryable is True
    assert result.error_code == "MEDIA_UPLOAD_RETRYABLE"
    assert result.pending_id is not None
    assert sleeps == [0.5, 1.0]
    assert client.file_replies == []
    rows = _pending_rows(app)
    assert len(rows) == 1
    assert rows[0]["attempts"] == 1
    assert rows[0]["state"] == "pending"
    assert rows[0]["payload_ref"] == task["pdf_path"]
    assert "MEDIA_UPLOAD_RETRYABLE" in rows[0]["last_error"]
    after = app.pipeline.task(task["task_id"])
    assert after["state"] == before["state"] == "SUCCEEDED"
    assert after["terminal_at"] == before["terminal_at"]


def test_parameter_upload_failure_is_non_retryable_and_queued(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames([{"errcode": 40013, "errmsg": "invalid bot"}])
    service, _ = _service(app, frames, FileReplyClient())

    result = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert result.status == "queued"
    assert result.retryable is False
    assert result.error_code == "MEDIA_UPLOAD_REJECTED"
    assert frames.count(CMD_INIT) == 1
    assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"


def test_reply_failure_queues_but_media_cache_is_kept(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames()
    client = FileReplyClient(fail_with=RuntimeError("WebSocket not connected"))
    service, _ = _service(app, frames, client)

    result = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert result.status == "queued"
    assert result.retryable is True
    assert result.error_code == "MEDIA_UPLOAD_RETRYABLE"
    # 上传已成功：缓存保留，重发时不需要再传一次。
    assert frames.count(CMD_INIT) == 1
    assert len(_cache_rows(app)) == 1
    rows = _pending_rows(app)
    assert len(rows) == 1 and rows[0]["attempts"] == 1
    assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"


def test_repeated_failures_upsert_one_pending_row_and_count_attempts(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames([ConnectionError("down")] * 6)
    service, _ = _service(app, frames, FileReplyClient())

    first = asyncio.run(service.deliver_task(FRAME, task["task_id"]))
    second = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert first.pending_id == second.pending_id
    rows = _pending_rows(app)
    assert len(rows) == 1
    assert rows[0]["attempts"] == 2


def test_expired_cache_trigger_reupload(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames()
    client = FileReplyClient()
    service, _ = _service(app, frames, client)

    first = asyncio.run(service.deliver_task(FRAME, task["task_id"]))
    app.clock.advance(days=4)
    second = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert first.cache_hit is False
    assert second.cache_hit is False
    assert frames.count(CMD_INIT) == 2
    assert len(client.file_replies) == 2


def test_hash_mismatch_refuses_to_send_and_queues(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    target = Path(app.settings.archive_path) / task["pdf_path"]
    target.write_bytes(b"%PDF-1.4 tampered")
    frames = FakeUploadFrames()
    service, _ = _service(app, frames, FileReplyClient())

    result = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert result.status == "queued"
    assert result.error_code == "MEDIA_FILE_HASH_MISMATCH"
    assert result.retryable is False
    assert frames.calls == []
    assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"


def test_file_too_large_for_local_limit_is_queued(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames()
    options = UploadOptions(chunk_size=4, max_chunks=2)
    service, _ = _service(app, frames, FileReplyClient(), options=options)

    result = asyncio.run(
        service.deliver_bytes(
            FRAME,
            task_id=task["task_id"],
            data=b"0123456789",
            file_name="big.pdf",
            chat_id="chat-1",
            user_id="zhangsan",
        )
    )

    assert result.status == "queued"
    assert result.error_code == "MEDIA_FILE_TOO_LARGE"
    assert frames.calls == []
    assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"


def test_deliver_task_requires_succeeded_state(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = need_org_task(app)
    service, _ = _service(app, FakeUploadFrames(), FileReplyClient())

    with pytest.raises(AppError) as excinfo:
        asyncio.run(service.deliver_task(FRAME, task["task_id"]))
    assert excinfo.value.code == "MEDIA_DELIVER_NOT_ALLOWED"


def test_deliver_task_requires_archived_pdf(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1", archive=False)
    service, _ = _service(app, FakeUploadFrames(), FileReplyClient())

    with pytest.raises(AppError) as excinfo:
        asyncio.run(service.deliver_task(FRAME, task["task_id"]))
    assert excinfo.value.code == "MEDIA_DELIVER_NO_PDF"


def test_reply_errcode_is_classified_and_queued(tmp_path):
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    frames = FakeUploadFrames()

    class RateLimitedClient(FileReplyClient):
        async def reply(self, frame, body, cmd=None):
            return {"errcode": 45009, "errmsg": "too many requests"}

    service, _ = _service(app, frames, RateLimitedClient())

    result = asyncio.run(service.deliver_task(FRAME, task["task_id"]))

    assert result.status == "queued"
    assert result.retryable is True
    assert result.error_code == "MEDIA_UPLOAD_RETRYABLE"
    assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"


def test_ingress_deliver_file_uses_real_client_paths(tmp_path):
    """装配级验证：ingress 绑客户端 → uploader 走 _ws_manager → sink 发 file 帧。"""
    app = make_app(tmp_path)
    seed_org(app)
    task = succeeded_task(app, "org-1")
    sink = AibotReplySink()
    client = FakeAibotClient()
    delivery = FileDeliveryService(
        db=app.db,
        tasks=app.tasks,
        cache=app.media_cache,
        notify=app.notify,
        ledger=app.ledger,
        clock=app.clock,
        sink=sink,
        archive_root=app.settings.archive_path,
    )
    ingress = WeComAibotIngress(
        gateway=app.gateway,
        sink=sink,
        settings=app.settings,
        provider=app.secrets,
        clock=app.clock,
        client=client,
        delivery=delivery,
    )

    result = asyncio.run(ingress.deliver_file(FRAME, task["task_id"]))

    assert result.status == "delivered"
    upload_cmds = [item["cmd"] for item in client._ws_manager.frames]
    assert upload_cmds[0] == CMD_INIT
    assert upload_cmds[-1] == CMD_FINISH
    assert client.raw_replies[-1]["body"] == {
        "msgtype": "file",
        "file": {"media_id": "media-integration"},
    }
    assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"

