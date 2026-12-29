"""uploadMedia 三步单测：分片、基址、md5、重试与错误分类全部用假帧覆盖。"""

from __future__ import annotations

import asyncio
import base64
import hashlib

import pytest

from app.gateway.wecom_media import (
    CHUNK_SIZE,
    CMD_CHUNK,
    CMD_FINISH,
    CMD_INIT,
    AibotUploadFrames,
    MediaUploadError,
    MediaUploader,
    UploadOptions,
    as_media_error,
    split_chunks,
)
from tests.media_support import FakeUploadFrames


def _uploader(frames, **options):
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    uploader = MediaUploader(frames, options=UploadOptions(**options), sleep=sleep)
    return uploader, sleeps


def test_three_step_flow_and_payloads():
    data = b"0123456789" + b"x"
    frames = FakeUploadFrames()
    uploader, _ = _uploader(frames, chunk_size=10)

    media = asyncio.run(uploader.upload(data, "invoice.pdf"))

    assert [cmd for cmd, _ in frames.calls] == [CMD_INIT, CMD_CHUNK, CMD_CHUNK, CMD_FINISH]
    init = frames.calls[0][1]
    assert init == {
        "type": "file",
        "filename": "invoice.pdf",
        "total_size": 11,
        "total_chunks": 2,
        "md5": hashlib.md5(data).hexdigest(),
    }
    first, second = frames.calls[1][1], frames.calls[2][1]
    assert first["upload_id"] == "upload-1"
    assert first["chunk_index"] == 0
    assert second["chunk_index"] == 1
    assert base64.b64decode(first["base64_data"]) == data[:10]
    assert base64.b64decode(second["base64_data"]) == data[10:]
    assert frames.calls[3][1] == {"upload_id": "upload-1"}

    assert media.media_id == "media-1"
    assert media.upload_id == "upload-1"
    assert media.total_chunks == 2
    assert media.total_size == 11
    assert media.md5 == hashlib.md5(data).hexdigest()


def test_chunk_index_base_one_is_switchable():
    frames = FakeUploadFrames()
    uploader, _ = _uploader(frames, chunk_size=4, chunk_index_base=1)

    asyncio.run(uploader.upload(b"abcdefgh", "a.pdf"))

    indexes = [body["chunk_index"] for cmd, body in frames.calls if cmd == CMD_CHUNK]
    assert indexes == [1, 2]


def test_md5_can_be_disabled():
    frames = FakeUploadFrames()
    uploader, _ = _uploader(frames, include_md5=False)

    asyncio.run(uploader.upload(b"abc", "a.pdf"))

    assert "md5" not in frames.calls[0][1]


def test_split_chunks_boundaries():
    assert split_chunks(b"", 5) == []
    assert split_chunks(b"0123456789", 5) == [b"01234", b"56789"]
    assert split_chunks(b"0123456789a", 5) == [b"01234", b"56789", b"a"]


def test_file_too_large_is_rejected_before_any_frame():
    frames = FakeUploadFrames()
    uploader, _ = _uploader(frames, chunk_size=5, max_chunks=2)

    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(uploader.upload(b"0123456789a", "big.pdf"))

    assert excinfo.value.code == "MEDIA_FILE_TOO_LARGE"
    assert excinfo.value.retryable is False
    assert frames.calls == []


def test_empty_file_is_rejected():
    uploader, _ = _uploader(FakeUploadFrames())
    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(uploader.upload(b"", "empty.pdf"))
    assert excinfo.value.code == "MEDIA_FILE_EMPTY"


def test_chunk_size_above_confirmed_limit_is_rejected():
    with pytest.raises(MediaUploadError) as excinfo:
        UploadOptions(chunk_size=CHUNK_SIZE + 1).validate()
    assert excinfo.value.code == "MEDIA_CHUNK_SIZE_UNSUPPORTED"


def test_network_error_is_retried_then_succeeds():
    frames = FakeUploadFrames([ConnectionError("temporary reset")])
    uploader, sleeps = _uploader(frames, chunk_size=8)

    media = asyncio.run(uploader.upload(b"0123456789", "a.pdf"))

    assert media.media_id == "media-1"
    assert frames.count(CMD_INIT) == 2
    assert sleeps == [0.5]


def test_retry_exhaustion_is_marked_retryable():
    frames = FakeUploadFrames([ConnectionError("down")] * 3)
    uploader, sleeps = _uploader(frames, max_attempts=3)

    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(uploader.upload(b"abc", "a.pdf"))

    assert excinfo.value.code == "MEDIA_UPLOAD_RETRYABLE"
    assert excinfo.value.retryable is True
    assert frames.count(CMD_INIT) == 3
    assert sleeps == [0.5, 1.0]


def test_parameter_error_is_not_retried():
    frames = FakeUploadFrames([{"errcode": 40013, "errmsg": "invalid bot"}])
    uploader, sleeps = _uploader(frames)

    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(uploader.upload(b"abc", "a.pdf"))

    assert excinfo.value.code == "MEDIA_UPLOAD_REJECTED"
    assert excinfo.value.retryable is False
    assert excinfo.value.errcode == "40013"
    assert frames.count(CMD_INIT) == 1
    assert sleeps == []


def test_rate_limit_error_is_retried():
    frames = FakeUploadFrames(
        [{"errcode": 45009, "errmsg": "too many requests"}, {"errcode": 0, "body": {"upload_id": "u-2"}}]
    )
    uploader, _ = _uploader(frames, chunk_size=8)

    media = asyncio.run(uploader.upload(b"0123456789", "a.pdf"))

    assert media.upload_id == "u-2"
    assert frames.count(CMD_INIT) == 2


def test_md5_mismatch_in_finish_ack_is_fatal():
    frames = FakeUploadFrames(finish_body={"md5": "deadbeef"})
    uploader, _ = _uploader(frames, chunk_size=8)

    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(uploader.upload(b"0123456789", "a.pdf"))

    assert excinfo.value.code == "MEDIA_UPLOAD_MD5_MISMATCH"
    assert excinfo.value.retryable is False
    assert frames.count(CMD_CHUNK) == 2


def test_missing_upload_id_is_protocol_error():
    frames = FakeUploadFrames([{"errcode": 0, "body": {}}])
    uploader, _ = _uploader(frames)

    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(uploader.upload(b"abc", "a.pdf"))

    assert excinfo.value.code == "MEDIA_UPLOAD_NO_UPLOAD_ID"
    assert excinfo.value.retryable is False


def test_missing_media_id_is_protocol_error():
    frames = FakeUploadFrames(media_id="")
    uploader, _ = _uploader(frames)

    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(uploader.upload(b"abc", "a.pdf"))

    assert excinfo.value.code == "MEDIA_UPLOAD_NO_MEDIA_ID"


def test_as_media_error_classifies_network_and_parameter():
    network = as_media_error(RuntimeError("WebSocket not connected"), stage="chunk[0]")
    assert network.retryable is True
    assert network.stage == "chunk[0]"

    parameter = as_media_error(RuntimeError("errcode=86003 errmsg=file rejected"), stage="init")
    assert parameter.retryable is False
    assert parameter.errcode == "86003"


class _FakeManager:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict, str]] = []

    async def send_reply(self, req_id, body, cmd):
        self.sent.append((req_id, dict(body), cmd))
        return {"errcode": 0}


class _ClientWithManager:
    def __init__(self) -> None:
        self._ws_manager = _FakeManager()


def test_adapter_sends_expected_cmd_and_req_id():
    client = _ClientWithManager()
    frames = AibotUploadFrames(client, req_id_factory=lambda cmd: f"rid-{cmd}")

    async def call():
        return await frames.send_upload_frame(CMD_INIT, {"type": "file"})

    assert asyncio.run(call()) == {"errcode": 0}
    req_id, body, cmd = client._ws_manager.sent[0]
    assert req_id == "rid-" + CMD_INIT
    assert body == {"type": "file"}
    assert cmd == CMD_INIT


def test_adapter_without_private_manager_reports_unsupported():
    frames = AibotUploadFrames(object())
    with pytest.raises(MediaUploadError) as excinfo:
        asyncio.run(frames.send_upload_frame(CMD_INIT, {}))
    assert excinfo.value.code == "MEDIA_UPLOAD_SDK_UNSUPPORTED"
    assert excinfo.value.retryable is False
