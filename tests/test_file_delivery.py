"""发票文件回传（A 通道）单测：缓存复用、失败入队、状态不被影响。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from pathlib import Path
from typing import Mapping

import pytest

from app.adapters.lemon_write_cli import LemonWriteCli as LemonCli, LemonWriteConfig as LemonCliConfig
from app.clock import iso
from app.errors import AppError
from app.gateway.file_delivery import FileDeliveryService
from app.gateway.wecom_ingress import WeComAibotIngress
from app.gateway.wecom_media import CMD_FINISH, CMD_INIT, MediaUploader, UploadOptions
from app.gateway.wecom_reply import AibotReplySink
from app.orchestrator.ports import ConfirmResult
from tests.console_support import need_org_task, succeeded_task
from tests.media_support import FakeUploadFrames, FileReplyClient
from tests.skeleton_support import ORDER_TEXT, make_app, seed_org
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



# --- 端到端（mock）：群消息 → 草稿 → 确认 → 投递 ----------------------------

CHAT_ID = "FIXTURE_CHAT_GROUP_0001"
# 确认只认授权确认人（config.example.json 的 authorized_confirmer_ids）
USER_ID = "zhangsan"
PDF_BYTES = b"%PDF-1.4 selftest-only"


class _PdfSubmit:
    """假提交适配器：把 PDF 写进 download_dir 并回 SUCCEEDED（不碰柠檬云）。"""

    def __init__(self) -> None:
        self.calls: list = []

    def confirm(self, request):
        self.calls.append(request)
        target = Path(request.download_dir) / "TEST-ONLY-0001.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(PDF_BYTES)
        return ConfirmResult(
            outcome="SUCCEEDED",
            submitted=True,
            invoice_no="TEST-ONLY-0001",
            invoice_date="2026-12-27",
            pdf_path=str(target),
            pdf_sha256=hashlib.sha256(PDF_BYTES).hexdigest(),
        )


def _draft_port(tmp_path: Path):
    """mock 子进程的真草稿适配器：产出可被 confirm 引用的任务文件。"""
    launcher = tmp_path / "launcher.exe"
    launcher.write_text("stub", encoding="utf-8")
    for name in ("runtime", "workspace", "cache"):
        (tmp_path / name).mkdir(exist_ok=True)
    task_file = tmp_path / "lemon-task.json"

    def runner(_cmd, _timeout):
        document = {
            "task_status": "drafted",
            "check_result": {"validation_passed": True, "validation_errors": []},
        }
        task_file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return 0, json.dumps(document, ensure_ascii=False) + f"\n任务状态已保存到 {task_file}\n", ""

    return LemonCli(
        LemonCliConfig(
            launcher=str(launcher),
            runtime_dir=str(tmp_path / "runtime"),
            workspace_dir=str(tmp_path / "workspace"),
            cache_dir=str(tmp_path / "cache"),
            target_version="0.1.10",
            api_key="TEST-API-KEY",
            timeout_seconds=5,
            throttle_seconds=0,
        ),
        runner=runner,
        sleeper=lambda _s: None,
    )


def _bind_single_org(app) -> None:
    """只绑一家主体：消息进来即可自动定主体，不必再私聊点选。"""
    now = iso(app.clock.now())
    with app.db.transaction() as tx:
        app.orgs.upsert(
            tx,
            tenant_id=app.settings.tenant_id,
            org_id="org-1",
            seller_name="杭州示例科技有限公司",
            seller_tax_no="91330100MA2ABCDE1X",
            default_invoice_type="数电普票",
            now=now,
        )
        app.bindings.add_org(
            tx,
            tenant_id=app.settings.tenant_id,
            chat_type="group",
            chat_id=CHAT_ID,
            org_id="org-1",
            created_by="test",
            now=now,
        )


def _text_frame(msgid: str, text: str) -> dict:
    return {
        "cmd": "aibot_msg_callback",
        "headers": {"req_id": f"req-{msgid}"},
        "body": {
            "msgid": msgid,
            "aibotid": "FIXTURE_AIBOT_0001",
            "chatid": CHAT_ID,
            "chattype": "group",
            "from": {"userid": USER_ID},
            "response_url": "https://example.invalid/response/FIXTURE_GROUP",
            "msgtype": "text",
            "text": {"content": text},
        },
    }


def _chain(tmp_path: Path, client_cls=FakeAibotClient):
    """装配：单主体群 + 假提交（成功）+ mock 草稿 + 真投递服务。"""
    sink = AibotReplySink()
    submit = _PdfSubmit()
    app = make_app(
        tmp_path,
        sink=sink,
        lemon={
            "mode": "stub",
            "allow_confirm": True,
            "workspace_dir": str(tmp_path / "lemon" / "workspace"),
        },
        draft=_draft_port(tmp_path),
        submit=submit,
    )
    _bind_single_org(app)
    frames = FakeUploadFrames()
    client = client_cls()
    delivery, _sleeps = _service(app, frames, client, options=UploadOptions(chunk_size=32))
    ingress = WeComAibotIngress(
        gateway=app.gateway,
        sink=sink,
        settings=app.settings,
        provider=app.secrets,
        clock=app.clock,
        client=client,
        delivery=delivery,
    )
    return app, ingress, client, frames, submit


def test_confirm_success_delivers_pdf_in_same_frame(tmp_path):
    """真开票成功点：confirm=SUCCEEDED + 产物落地 → 同一帧被动回复 PDF。"""
    app, ingress, client, frames, submit = _chain(tmp_path)
    try:
        first = asyncio.run(ingress.process_frame(_text_frame("msg-o1", ORDER_TEXT)))
        assert first.accepted and first.task_id
        task_id = first.task_id
        app.pipeline.quote(task_id)
        app.pipeline.draft(task_id)
        app.pipeline.request_confirm(task_id)

        armed = asyncio.run(ingress.process_frame(_text_frame("msg-c1", "确认开票")))
        assert "再回复一次" in armed.reply.text
        done = asyncio.run(ingress.process_frame(_text_frame("msg-c2", "确认开票")))

        assert submit.calls, "确认第二句必须真的走到提交"
        assert "TEST-ONLY-0001" in done.reply.text
        # 文件帧与文本回复共用同一个 req_id（被动回复，不另开主动发送）
        file_replies = [
            item for item in client.raw_replies if item["body"].get("msgtype") == "file"
        ]
        assert len(file_replies) == 1
        assert file_replies[0]["frame"]["headers"]["req_id"] == "req-msg-c2"
        assert file_replies[0]["body"]["file"]["media_id"] == "media-1"
        assert frames.count(CMD_INIT) == 1 and frames.count(CMD_FINISH) == 1

        task = app.pipeline.task(task_id)
        assert task["state"] == "SUCCEEDED"
        assert task["archive_state"] == "ARCHIVED"       # 投递前自动落档
        assert task["pdf_sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
        assert len(_cache_rows(app)) == 1
        assert [row["action"] for row in _audits(app, task_id)].count("media.deliver") == 1
    finally:
        app.close()


def test_delivery_failure_does_not_touch_invoice_result(tmp_path):
    """投递失败只入 pending_notify + 审计，开票结果与状态一律不动。"""

    class FileFailClient(FakeAibotClient):
        async def reply(self, frame, body, cmd=None):
            if isinstance(body, Mapping) and body.get("msgtype") == "file":
                return {"errcode": 50001, "errmsg": "file reply rejected"}
            return await super().reply(frame, body, cmd)

    app, ingress, client, _frames, submit = _chain(tmp_path, FileFailClient)
    try:
        first = asyncio.run(ingress.process_frame(_text_frame("msg-o1", ORDER_TEXT)))
        task_id = first.task_id
        app.pipeline.quote(task_id)
        app.pipeline.draft(task_id)
        app.pipeline.request_confirm(task_id)
        asyncio.run(ingress.process_frame(_text_frame("msg-c1", "确认开票")))
        asyncio.run(ingress.process_frame(_text_frame("msg-c2", "确认开票")))

        task = app.pipeline.task(task_id)
        assert task["state"] == "SUCCEEDED"                # 票已开成，状态不变
        assert task["archive_state"] == "ARCHIVED"
        pending = _pending_rows(app)
        assert len(pending) == 1
        assert pending[0]["task_id"] == task_id
        assert "MEDIA" in (pending[0]["last_error"] or "")
        delivered = [row for row in _audits(app, task_id) if row["action"] == "media.deliver"]
        assert delivered and delivered[-1]["outcome"] == "error"
    finally:
        app.close()
