"""AuthState v1 正例 / 反例（路线图 §3.3）。

重点：契约级禁令（无 code / sms_code / verify_code）、确认弹窗只允许四要素、
探针结论白名单枚举 + 自由文本兜底、CDP 端口固定 9222。
"""

import pytest

import fixtures as F
from contracts.validator import ContractValidationError, validate


def test_valid_auth_state_passes():
    validate(F.auth_state())


def test_cdp_port_is_fixed_9222():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.auth_state(cdp_port=9333))
    assert "SCHEMA_CONST" in F.rules(exc.value)
    assert "/cdp_port" in F.pointers(exc.value)


def test_state_enum_is_closed():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.auth_state(state="READY"))
    assert "SCHEMA_ENUM" in F.rules(exc.value)


def test_probe_result_prefers_whitelist_enum():
    payload = F.auth_state(last_probe_result="短信已发至尾号 8888")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "AUTH_PROBE_RESULT_FREETEXT" in F.rules(exc.value)
    assert "/last_probe_result" in F.pointers(exc.value)


def test_probe_free_text_allowed_only_with_sha256():
    payload = F.auth_state(
        last_probe_result="短信已发至尾号 8888",
        last_probe_result_sha256=F.SHA_A,
    )
    validate(payload)


def test_confirm_dialog_allows_exactly_four_elements():
    payload = F.auth_state()
    F.deep_set(payload, "ticket.confirm_dialog.sms_digits", "6")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_ADDITIONAL_PROPERTY" in F.rules(exc.value)
    assert "/ticket/confirm_dialog/sms_digits" in F.pointers(exc.value)


def test_confirm_dialog_requires_all_four_elements():
    payload = F.auth_state()
    F.deep_del(payload, "ticket.confirm_dialog.requested_at")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_REQUIRED" in F.rules(exc.value)
    assert "/ticket/confirm_dialog/requested_at" in F.pointers(exc.value)


def test_sms_code_field_is_forbidden():
    payload = F.auth_state()
    F.deep_set(payload, "ticket.sms_code", "123456")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "FORBIDDEN_SECRET_FIELD" in F.rules(exc.value)
    assert "/ticket/sms_code" in F.pointers(exc.value)


def test_verify_code_field_is_forbidden():
    payload = F.auth_state()
    payload["verify_code"] = "123456"
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "FORBIDDEN_SECRET_FIELD" in F.rules(exc.value)


def test_missing_probe_time_is_required():
    payload = F.auth_state()
    del payload["last_probe_at"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_REQUIRED" in F.rules(exc.value)
    assert "/last_probe_at" in F.pointers(exc.value)


def test_naive_timestamp_rejected():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.auth_state(last_probe_at="2026-12-27T10:00:00"))
    assert "SCHEMA_FORMAT" in F.rules(exc.value)


def test_relogin_fail_code_must_be_normalized_code():
    payload = F.auth_state()
    F.deep_set(payload, "relogin.fail_code", "登录失败")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_PATTERN" in F.rules(exc.value)
    assert "/relogin/fail_code" in F.pointers(exc.value)
