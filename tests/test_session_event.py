"""SessionEvent v1 正例 / 反例（路线图 §3.1）。"""

import pytest

import fixtures as F
from contracts.validator import ContractValidationError, validate, validate_schema_only


def test_valid_event_passes():
    validate(F.session_event())


def test_missing_required_field_reports_pointer_and_chinese():
    payload = F.session_event()
    del payload["event_id"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_REQUIRED" in F.rules(exc.value)
    assert "/event_id" in F.pointers(exc.value)
    assert "缺少必填字段" in str(exc.value)


def test_image_message_rejected_in_phase_one():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.session_event(msg_type="image"))
    assert "SESSION_MSG_TYPE_REJECTED" in F.rules(exc.value)


def test_single_chat_is_accepted_since_s8():
    # S8 起单聊放开：单聊没有 chatid 是企微协议正常形态，不再按"一期只接群聊"拒收。
    payload = F.session_event(chat_type="single", chat_id="")
    validate(payload)


def test_unknown_chat_type_still_rejected():
    payload = F.session_event(chat_type="personal")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_ENUM" in F.rules(exc.value)


def test_attachments_must_stay_empty():
    payload = F.session_event()
    payload["attachments"] = [{"media_id": "m1"}]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert {"SCHEMA_MAX_ITEMS", "SESSION_ATTACHMENTS_NOT_EMPTY"} & F.rules(exc.value)
    assert "/attachments" in F.pointers(exc.value)


def test_reply_mode_must_be_passive():
    payload = F.session_event()
    F.deep_set(payload, "reply.mode", "stream")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_CONST" in F.rules(exc.value)
    assert "/reply/mode" in F.pointers(exc.value)


def test_passive_reply_requires_token():
    payload = F.session_event()
    del payload["reply"]["token"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_REQUIRED" in F.rules(exc.value)
    assert "/reply/token" in F.pointers(exc.value)


def test_cookie_field_is_forbidden():
    payload = F.session_event()
    payload["cookie"] = "sessionid=plain"
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "FORBIDDEN_SECRET_FIELD" in F.rules(exc.value)
    assert "/cookie" in F.pointers(exc.value)


def test_timestamp_must_carry_timezone():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.session_event(received_at="2026-12-27T10:00:00"))
    assert "SCHEMA_FORMAT" in F.rules(exc.value)
    assert "/received_at" in F.pointers(exc.value)


def test_raw_hash_must_be_sha256():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.session_event(raw_hash="not-a-hash"))
    assert "SCHEMA_PATTERN" in F.rules(exc.value)


def test_unknown_field_is_ignored():
    payload = F.session_event()
    payload["future_v2_field"] = {"anything": 1}
    validate(payload)


def test_schema_only_accepts_non_text_but_contract_rejects():
    payload = F.session_event(msg_type="file")
    validate_schema_only(payload)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SESSION_MSG_TYPE_REJECTED" in F.rules(exc.value)
