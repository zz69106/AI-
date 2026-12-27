"""OrgSelectTicket v1 正例 / 反例（路线图 §3.7）。"""

import datetime as dt

import pytest

import fixtures as F
from contracts.validator import (
    ContractValidationError,
    collect_ticket_redeem_issues,
    collect_ticket_set_issues,
    validate,
)


def test_valid_ticket_passes():
    validate(F.ticket(), org_catalog=F.org_catalog())


def test_ttl_must_be_five_minutes():
    payload = F.ticket(expire_at="2026-12-27T10:05:01+08:00")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TICKET_TTL" in F.rules(exc.value)
    assert "/expire_at" in F.pointers(exc.value)


def test_ttl_must_be_positive():
    payload = F.ticket(expire_at="2026-12-27T09:59:00+08:00")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TICKET_TTL" in F.rules(exc.value)


def test_redeemed_state_requires_redeemer():
    payload = F.redeemed_ticket()
    del payload["redeemed_by"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TICKET_REDEEMED_FIELDS" in F.rules(exc.value)
    assert "/redeemed_by" in F.pointers(exc.value)


def test_issued_state_must_not_carry_redeem_fields():
    payload = F.ticket(redeemed_at="2026-12-27T10:01:00+08:00")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TICKET_ISSUED_DIRTY" in F.rules(exc.value)


def test_proxy_redeem_requires_mode_and_reason():
    payload = F.ticket(
        state="redeemed",
        redeemed_at="2026-12-27T10:01:00+08:00",
        redeemed_by="user_lisi",
    )
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    rules = F.rules(exc.value)
    assert "TICKET_PROXY_MODE_REQUIRED" in rules
    assert "TICKET_PROXY_REASON_REQUIRED" in rules


def test_proxy_redeem_with_reason_passes():
    payload = F.redeemed_ticket(
        redeemed_by="user_lisi",
        redeem_mode="proxy",
        proxy_reason="本人不在机位，由组长代点",
    )
    validate(payload)


def test_cross_tenant_org_is_rejected():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.ticket(), org_catalog={"tenant_demo": ["org_demo_02"]})
    assert "CROSS_TENANT_ORG" in F.rules(exc.value)
    assert F.error_codes(exc.value) == {"INV-2004"}


def test_card_digest_tail_must_match_task_ref():
    payload = F.ticket()
    F.deep_set(payload, "task_digest.task_ref_tail6", "zzzzzz")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "TICKET_DIGEST_MISMATCH" in F.rules(exc.value)
    assert "/task_digest/task_ref_tail6" in F.pointers(exc.value)


def test_card_digest_is_required():
    payload = F.ticket()
    del payload["task_digest"]
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "SCHEMA_REQUIRED" in F.rules(exc.value)
    assert "/task_digest" in F.pointers(exc.value)


def test_ticket_id_length_proxy_for_128bit():
    with pytest.raises(ContractValidationError) as exc:
        validate(F.ticket(ticket_id="short"))
    assert "SCHEMA_MIN_LENGTH" in F.rules(exc.value)
    assert "/ticket_id" in F.pointers(exc.value)


def test_digest_amount_must_be_cent_integer():
    payload = F.ticket()
    F.deep_set(payload, "task_digest.amount_with_tax", 106000.0)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "AMOUNT_MUST_BE_CENT" in F.rules(exc.value)


def test_redeem_succeeds_for_matching_issued_ticket():
    now = dt.datetime.fromisoformat("2026-12-27T10:02:00+08:00")
    issues = collect_ticket_redeem_issues(
        F.ticket(),
        user_id="user_zhangsan",
        org_id="org_demo_01",
        tenant_id="tenant_demo",
        now=now,
    )
    assert issues == []


def test_redeem_twice_returns_inv_2003():
    now = dt.datetime.fromisoformat("2026-12-27T10:02:00+08:00")
    issues = collect_ticket_redeem_issues(
        F.redeemed_ticket(),
        user_id="user_zhangsan",
        org_id="org_demo_01",
        tenant_id="tenant_demo",
        now=now,
    )
    assert "TICKET_NOT_ISSUED" in {issue.rule for issue in issues}
    assert {"INV-2003"} == {issue.error_code for issue in issues if issue.error_code}


def test_redeem_expired_ticket_returns_inv_2003():
    now = dt.datetime.fromisoformat("2026-12-27T10:10:00+08:00")
    issues = collect_ticket_redeem_issues(
        F.ticket(),
        user_id="user_zhangsan",
        org_id="org_demo_01",
        tenant_id="tenant_demo",
        now=now,
    )
    assert "TICKET_EXPIRED" in {issue.rule for issue in issues}


def test_redeem_after_task_org_bound_returns_inv_2003_and_no_new_lock():
    now = dt.datetime.fromisoformat("2026-12-27T10:02:00+08:00")
    issues = collect_ticket_redeem_issues(
        F.ticket(),
        user_id="user_zhangsan",
        org_id="org_demo_01",
        tenant_id="tenant_demo",
        task=F.invoice_task(),
        now=now,
    )
    assert "TASK_ORG_ALREADY_BOUND" in {issue.rule for issue in issues}
    assert {"INV-2003"} == {issue.error_code for issue in issues if issue.error_code}


def test_cross_tenant_redeem_returns_inv_2004():
    now = dt.datetime.fromisoformat("2026-12-27T10:02:00+08:00")
    issues = collect_ticket_redeem_issues(
        F.ticket(),
        user_id="user_zhangsan",
        org_id="org_demo_01",
        tenant_id="tenant_other",
        now=now,
    )
    assert {"INV-2004"} == {issue.error_code for issue in issues if issue.error_code}


def test_single_issued_ticket_per_task_ref():
    first = F.ticket()
    second = F.ticket(ticket_id="tkt_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    issues = collect_ticket_set_issues([first, second])
    assert "TICKET_SINGLE_ISSUED" in {issue.rule for issue in issues}


def test_no_reissue_after_redeemed():
    issues = collect_ticket_set_issues([F.redeemed_ticket(), F.ticket()])
    assert "TICKET_REISSUE_AFTER_REDEEM" in {issue.rule for issue in issues}


def test_fresh_issue_after_revoked_is_allowed():
    revoked = F.ticket(state="revoked")
    issued = F.ticket(ticket_id="tkt_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
    assert collect_ticket_set_issues([revoked, issued]) == []
