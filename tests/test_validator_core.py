"""校验器核心：按 schema_version 分派、JSON Pointer、中文报错、CLI。"""

import json

import pytest

import fixtures as F
from contracts.validator import (
    ContractValidationError,
    build_pointer,
    collect_issues,
    load_schema,
    main,
    supported_versions,
    validate,
    validate_schema_only,
)


def test_five_contracts_are_registered():
    assert len(supported_versions()) == 5
    assert set(supported_versions()) == {
        "session_event/1",
        "invoice_task/1",
        "auth_state/1",
        "config/1",
        "org_select_ticket/1",
    }


@pytest.mark.parametrize("version", supported_versions())
def test_schema_metadata_is_complete(version):
    schema = load_schema(version)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"].startswith("https://")
    assert schema["title"]
    assert schema["description"]
    assert schema["type"] == "object"


def test_unknown_schema_version_is_rejected():
    with pytest.raises(ContractValidationError) as exc:
        validate({"schema_version": "invoice_task/2"})
    assert "SCHEMA_VERSION_UNKNOWN" in {issue.rule for issue in exc.value.issues}
    assert "/schema_version" in {issue.pointer for issue in exc.value.issues}


def test_missing_schema_version_is_rejected():
    with pytest.raises(ContractValidationError) as exc:
        validate({"task_id": "x"})
    assert "SCHEMA_VERSION_MISSING" in {issue.rule for issue in exc.value.issues}


def test_non_object_payload_is_rejected():
    with pytest.raises(ContractValidationError) as exc:
        validate(["not", "an", "object"])
    issue = exc.value.issues[0]
    assert issue.rule == "PAYLOAD_NOT_OBJECT"
    assert issue.pointer == ""


def test_nested_required_pointer_is_precise():
    payload = F.auth_state()
    F.deep_del(payload, "ticket.confirm_dialog.requested_at")
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "/ticket/confirm_dialog/requested_at" in {
        issue.pointer for issue in exc.value.issues
    }


def test_pointer_escapes_slash_and_tilde():
    assert build_pointer(["a/b", "c~d", 0]) == "/a~1b/c~0d/0"


def test_schema_only_skips_semantic_rules():
    payload = F.wait_auth_task(remote_task_file="lemon_task_0001")
    validate_schema_only(payload)
    with pytest.raises(ContractValidationError) as exc:
        validate(payload)
    assert "WAIT_AUTH_AFTER_SUBMIT" in {issue.rule for issue in exc.value.issues}


def test_collect_issues_does_not_raise():
    issues = collect_issues(F.session_event(msg_type="image"))
    assert issues and all(issue.pointer.startswith("/") for issue in issues)


def test_issue_text_contains_pointer_and_chinese():
    payload = F.ticket()
    F.deep_set(payload, "task_digest.task_ref_tail6", "zzzzzz")
    issues = collect_issues(payload)
    text = "\n".join(str(issue) for issue in issues)
    assert "/task_digest/task_ref_tail6" in text
    assert "task_ref" in text
    assert "不一致" in text or "中文" in text


def test_cli_reports_pass_and_fail(tmp_path, capsys):
    good = tmp_path / "good.json"
    bad = tmp_path / "bad.json"
    good.write_text(json.dumps(F.session_event(), ensure_ascii=False), encoding="utf-8")
    bad_payload = F.session_event()
    del bad_payload["event_id"]
    bad.write_text(json.dumps(bad_payload, ensure_ascii=False), encoding="utf-8")

    assert main([str(good)]) == 0
    captured = capsys.readouterr()
    assert "通过" in captured.out

    assert main([str(bad)]) == 1
    captured = capsys.readouterr()
    assert "/event_id" in captured.out
    assert "缺少必填字段" in captured.out
