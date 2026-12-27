"""InvoiceTask v1 正例 / 反例（路线图 §3.2 / §3.2.1）。

重点覆盖：终态之间不可互转、UNKNOWN 只走人工对账、org_id 写入即不可变、
lock_key 不含 user_id/chat_id、金额用分、跨机构 INV-2004、模型 org_id 丢弃记 INV-2005、
WAIT_AUTH 只在提交前进入。
"""

import copy
import inspect

import pytest

import fixtures as F
from contracts.validator import (
    ContractValidationError,
    collect_task_update_issues,
    compute_lock_key,
    sanitize_model_output,
    validate,
    validate_task_transition,
    validate_task_update,
)


def test_valid_parsed_task_passes():
    validate(F.invoice_task())


@pytest.mark.parametrize(
    "builder",
    [F.quoted_task, F.submitted_task, F.succeeded_task, F.unknown_task, F.wait_auth_task, F.need_org_task],
)
def test_valid_states_pass(builder):
    validate(builder(), org_catalog=F.org_catalog())


def test_terminal_states_cannot_convert_to_each_other():
    payload = F.succeeded_task()
    F.deep_set(payload, "state", "CANCELLED")
    payload["state_history"].append({"state": "CANCELLED", "at": F.TS["done"], "by": "ops"})
    payload["terminal_at"] = F.TS["done"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TERMINAL_TRANSITION" in F.rules(exc.value)


def test_terminal_transition_is_also_blocked_at_update_layer():
    previous = F.succeeded_task()
    updated = copy.deepcopy(previous)
    updated["state"] = "EXPIRED"
    with pytest.raises(ContractValidationError) as exc:
        validate_task_update(previous, updated)
    assert "TERMINAL_TRANSITION" in F.rules(exc.value)


def test_unknown_cannot_auto_retry():
    payload = F.unknown_task()
    payload["state_history"].append({"state": "FAILED_RETRYABLE", "at": F.TS["unknown"], "by": "M2"})
    payload["state"] = "FAILED_RETRYABLE"
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "UNKNOWN_MANUAL_ONLY" in F.rules(exc.value)


def test_unknown_cannot_auto_close():
    payload = F.unknown_task()
    payload["state_history"].append({"state": "CANCELLED", "at": F.TS["done"], "by": "M2"})
    payload["state"] = "CANCELLED"
    payload["terminal_at"] = F.TS["done"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "UNKNOWN_MANUAL_ONLY" in F.rules(exc.value)


def test_unknown_to_success_requires_manual_reconcile():
    payload = F.unknown_task()
    payload["state_history"].append({"state": "SUCCEEDED", "at": F.TS["done"], "by": "ops"})
    payload["state"] = "SUCCEEDED"
    payload["terminal_at"] = F.TS["done"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "UNKNOWN_RECONCILE_REQUIRED" in F.rules(exc.value)


def test_unknown_to_success_with_reconcile_passes():
    payload = F.unknown_task()
    payload["state_history"].append({"state": "SUCCEEDED", "at": F.TS["done"], "by": "ops"})
    payload["state"] = "SUCCEEDED"
    payload["terminal_at"] = F.TS["done"]
    payload["reconcile"] = {
        "by": "user_admin",
        "at": F.TS["done"],
        "evidence": "税局后台查询到该发票号",
        "conclusion": "已开票",
    }
    payload.update(
        {
            "invoice_no": "24310000000012345678",
            "invoice_date": "2026-12-27",
            "pdf_path": "2026/12/24310000000012345678.pdf",
            "pdf_sha256": F.SHA_D,
        }
    )
    validate(payload)


def test_unknown_to_failed_final_with_reconcile_passes():
    payload = F.unknown_task()
    payload["state_history"].append({"state": "FAILED_FINAL", "at": F.TS["done"], "by": "ops"})
    payload["state"] = "FAILED_FINAL"
    payload["terminal_at"] = F.TS["done"]
    payload["reconcile"] = {
        "by": "user_admin",
        "at": F.TS["done"],
        "evidence": "税局无此发票记录",
    }
    validate(payload)


def test_wait_auth_requires_remote_task_file_empty():
    payload = F.wait_auth_task(remote_task_file="lemon_task_0001")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "WAIT_AUTH_AFTER_SUBMIT" in F.rules(exc.value)
    assert "/remote_task_file" in F.pointers(exc.value)


def test_wait_auth_requires_resume_deadline():
    payload = F.wait_auth_task()
    del payload["suspend"]["resume_deadline"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "WAIT_AUTH_DEADLINE" in F.rules(exc.value)


def test_wait_auth_cannot_be_entered_after_submitting():
    payload = F.submitted_task()
    payload["state_history"].append({"state": "WAIT_AUTH", "at": F.TS["wait_auth"], "by": "M2"})
    payload["state"] = "WAIT_AUTH"
    payload["suspend"] = {
        "reason": "WAIT_AUTH",
        "since": F.TS["wait_auth"],
        "resume_deadline": "2026-12-27T10:31:00+08:00",
    }
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "INVALID_TRANSITION" in F.rules(exc.value)


def test_wait_auth_transition_helper_accepts_pre_submit_only():
    validate_task_transition("AWAIT_CONFIRM", "WAIT_AUTH", F.wait_auth_task())
    with pytest.raises(ContractValidationError):
        validate_task_transition("SUBMITTING", "WAIT_AUTH", F.wait_auth_task())


def test_quote_required_after_quoted():
    payload = F.quoted_task()
    del payload["quote_id"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "QUOTE_REQUIRED" in F.rules(exc.value)
    assert "/quote_id" in F.pointers(exc.value)


def test_need_org_must_not_hold_lock_key():
    payload = F.need_org_task(lock_key=F.SHA_D)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "LOCK_KEY_WITHOUT_ORG" in F.rules(exc.value)
    assert "/lock_key" in F.pointers(exc.value)


def test_need_org_requires_pending_window():
    payload = F.need_org_task()
    del payload["org_pending"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "NEED_ORG_PENDING_WINDOW" in F.rules(exc.value)


def test_org_id_immutable_after_binding():
    previous = F.invoice_task()
    updated = copy.deepcopy(previous)
    updated["org_id"] = "org_demo_02"
    with pytest.raises(ContractValidationError) as exc:
        validate_task_update(previous, updated)
    assert "ORG_IMMUTABLE" in F.rules(exc.value)
    assert "/org_id" in F.pointers(exc.value)


def test_org_bound_at_and_source_share_the_lock():
    previous = F.invoice_task()
    updated = copy.deepcopy(previous)
    updated["org_source"] = "manual"
    issues = collect_task_update_issues(previous, updated)
    assert {issue.rule for issue in issues} == {"ORG_IMMUTABLE"}
    assert {issue.pointer for issue in issues} == {"/org_source"}


def test_terminal_state_field_lock_allows_documented_columns_only():
    previous = F.succeeded_task()
    updated = copy.deepcopy(previous)
    updated["buyer_name"] = "被改写的客户名"
    updated["pdf_path"] = "2026/12/24310000000012345678_v2.pdf"
    issues = collect_task_update_issues(previous, updated)
    rules = {issue.rule for issue in issues}
    pointers = {issue.pointer for issue in issues}
    assert "TERMINAL_FIELD_LOCKED" in rules
    assert "/buyer_name" in pointers
    assert "/pdf_path" not in pointers


def test_terminal_at_required_for_terminal_state():
    payload = F.succeeded_task(terminal_at=None)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TERMINAL_AT_REQUIRED" in F.rules(exc.value)


def test_amount_must_be_integer_cent_not_float_yuan():
    payload = F.invoice_task(amount_total=100000.0)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "AMOUNT_MUST_BE_CENT" in F.rules(exc.value)
    assert "/amount_total" in F.pointers(exc.value)


def test_fractional_yuan_is_rejected_by_schema():
    payload = F.invoice_task(tax_total=1000.5)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_TYPE" in F.rules(exc.value)


def test_item_unit_price_must_be_cent_integer():
    payload = F.invoice_task()
    payload["items"][0]["unit_price"] = 1000.0
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "AMOUNT_MUST_BE_CENT" in F.rules(exc.value)
    assert "/items/0/unit_price" in F.pointers(exc.value)


def test_cross_tenant_org_is_rejected_with_inv_2004():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.invoice_task(), org_catalog={"tenant_demo": ["org_other"]})
    assert "CROSS_TENANT_ORG" in F.rules(exc.value)
    assert F.error_codes(exc.value) == {"INV-2004"}
    assert "/org_id" in F.pointers(exc.value)


def test_org_source_cannot_be_model():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.invoice_task(org_source="model"))
    assert "SCHEMA_ENUM" in F.rules(exc.value)
    assert "/org_source" in F.pointers(exc.value)


def test_model_output_org_id_is_dropped_and_recorded_as_inv_2005():
    raw = {
        "intent": "create_invoice",
        "slots": {"buyer_name": "示例客户有限公司", "org_id": "org_evil"},
        "org_id": "org_evil",
    }
    snapshot = copy.deepcopy(raw)
    result = sanitize_model_output(raw)
    assert raw == snapshot, "净化不得改写入参"
    assert "org_id" not in result.value
    assert "org_id" not in result.value["slots"]
    assert set(result.dropped) == {"/org_id", "/slots/org_id"}
    assert set(result.error_codes) == {"INV-2005"}
    assert all(issue.pointer.startswith("/") for issue in result.issues)


def test_lock_key_signature_has_no_user_or_chat_inputs():
    parameters = set(inspect.signature(compute_lock_key).parameters)
    assert "user_id" not in parameters
    assert "chat_id" not in parameters
    assert {"corpid", "org_id", "buyer_tax_no", "amount_cent", "invoice_type", "items"} <= parameters


def test_lock_key_is_stable_across_whitespace_case_and_separators():
    kwargs = {
        "corpid": "ww_demo_corp",
        "org_id": "org_demo_01",
        "amount_cent": 106000,
        "invoice_type": "数电普票",
        "items": F.items(),
    }
    first = compute_lock_key(buyer_tax_no="91320000MA1FL0BUY1", **kwargs)
    second = compute_lock_key(buyer_tax_no=" 91320000ma1fl0buy1 - ", **kwargs)
    assert first == second


def test_lock_key_changes_with_org_or_amount():
    base = {
        "corpid": "ww_demo_corp",
        "org_id": "org_demo_01",
        "buyer_tax_no": "91320000MA1FL0BUY1",
        "amount_cent": 106000,
        "invoice_type": "数电普票",
        "items": F.items(),
    }
    baseline = compute_lock_key(**base)
    assert compute_lock_key(**{**base, "org_id": "org_demo_02"}) != baseline
    assert compute_lock_key(**{**base, "amount_cent": 106001}) != baseline
    assert compute_lock_key(**{**base, "corpid": "ww_other"}) != baseline


def test_lock_key_requires_org_id():
    with pytest.raises(ValueError):
        compute_lock_key(
            corpid="ww_demo_corp",
            org_id=None,
            buyer_tax_no="91320000MA1FL0BUY1",
            amount_cent=106000,
            invoice_type="数电普票",
            items=F.items(),
        )


def test_absolute_artifact_path_is_rejected():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.invoice_task(pdf_path="E:/invoice/archive/2026/12/a.pdf"))
    assert "SCHEMA_PATTERN" in F.rules(exc.value)
    assert "/pdf_path" in F.pointers(exc.value)


def test_state_history_last_must_match_state():
    payload = F.invoice_task()
    payload["state"] = "QUOTED"
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "STATE_HISTORY_LAST_MISMATCH" in F.rules(exc.value)


def test_naive_terminal_at_is_rejected():
    payload = F.succeeded_task()
    payload["terminal_at"] = "2026-12-27T10:03:00"
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_FORMAT" in F.rules(exc.value)


def test_recoverable_to_submitting_reuses_task_file_semantically():
    payload = F.unknown_task()
    payload["state_history"].append({"state": "FAILED_RETRYABLE", "at": F.TS["done"], "by": "M3"})
    payload["state"] = "FAILED_RETRYABLE"
    payload["attempt"] = 1
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    # UNKNOWN 已提交，禁止经 FAILED_RETRYABLE 自动重试
    assert "UNKNOWN_MANUAL_ONLY" in F.rules(exc.value)


def test_unknown_task_must_not_have_terminal_at():
    payload = F.unknown_task(terminal_at=F.TS["done"])
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TERMINAL_AT_NOT_ALLOWED" in F.rules(exc.value)


def test_timestamp_field_requires_offset():
    payload = F.invoice_task(updated_at="2026-12-27 10:00:10")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_FORMAT" in F.rules(exc.value)


def test_unknown_state_is_rejected():
    payload = F.invoice_task(state="SUCCESS")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_ENUM" in F.rules(exc.value)


def test_redact_applied_must_be_true():
    payload = F.invoice_task(redact_applied=False)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_CONST" in F.rules(exc.value)
    assert "/redact_applied" in F.pointers(exc.value)


def test_lock_key_ignores_lock_owner_and_event_identity():
    """换人 / 换群不改变锁键：lock_owner 只展示，user_id / chat_id 不参与计算。"""
    left = F.invoice_task(lock_owner="chat_group_01 / user_zhangsan", event_id="m1", trace_id="t1")
    right = F.invoice_task(lock_owner="chat_group_09 / user_lisi", event_id="m2", trace_id="t2")

    def key(task):
        return compute_lock_key(
            corpid="ww_demo_corp",
            org_id=task["org_id"],
            buyer_tax_no=task["buyer_tax_no"],
            amount_cent=task["amount_with_tax"],
            invoice_type=task["invoice_type"],
            items=task["items"],
        )

    assert key(left) == key(right)
