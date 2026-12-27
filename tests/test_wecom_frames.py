"""长连接帧映射：四元组、单聊空 chatid、enter_chat 事件。

fixture 来自官方文档的真实帧结构，所有 chatid / userid / msgid / req_id 均已替换为
FIXTURE_ 前缀的合成值（见 tests/fixtures/wecom/*.json）。
"""

from __future__ import annotations

import pytest

from app.gateway.wecom_frames import IngressFrameError, frame_to_session_frame
from tests.wecom_support import load_frame

NOW = "2026-12-27T06:00:00.000+00:00"


def _map(frame: dict) -> dict:
    return frame_to_session_frame(
        frame,
        corpid="ww-test-corp",
        agent_id="1000002",
        received_at=NOW,
    )


def test_group_frame_maps_four_tuple_and_text():
    flat = _map(load_frame("group_text.json"))

    assert flat["msgid"] == "FIXTURE_MSG_GROUP_0001="
    assert flat["chatid"] == "FIXTURE_CHAT_GROUP_0001"
    assert flat["chattype"] == "group"
    assert flat["userid"] == "FIXTURE_USER_ZHANGSAN"
    assert flat["msgtype"] == "text"
    assert flat["text"].startswith("给杭州测试贸易有限公司")
    assert flat["source"] == "ws"
    assert flat["reply_token"] == "FIXTURE_REQ_GROUP_0001"
    assert len(flat["raw_hash"]) == 64


def test_single_frame_without_chatid_is_normal_protocol_shape():
    flat = _map(load_frame("single_text.json"))

    # 官方协议：chatid 仅群聊返回；单聊缺失不是错误。
    assert flat["chatid"] == ""
    assert flat["chattype"] == "single"
    assert flat["userid"] == "FIXTURE_USER_LISI"
    assert flat["msgid"] == "FIXTURE_MSG_SINGLE_0001="


def test_enter_chat_event_defaults_to_single_and_empty_chatid():
    flat = _map(load_frame("enter_chat_event.json"))

    assert flat["chatid"] == ""
    assert flat["chattype"] == "single"
    assert flat["msgtype"] == "event"
    assert flat["text"] == ""
    assert flat["eventtype"] == "enter_chat"
    assert flat["userid"] == "FIXTURE_USER_WANGWU"


def test_unknown_msgtype_maps_to_unsupported_not_crash():
    frame = load_frame("group_text.json")
    frame["body"]["msgtype"] = "mixed"

    flat = _map(frame)

    assert flat["msgtype"] == "unsupported"
    assert flat["text"] == ""


def test_missing_msgid_is_dropped_before_ledger():
    frame = load_frame("group_text.json")
    frame["body"].pop("msgid")

    with pytest.raises(IngressFrameError):
        _map(frame)
