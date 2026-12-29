"""真提交开票（confirm_invoice）：闸门、锁、状态迁移与结果解析。

全程 mock 子进程与下载器——**不调用柠檬云**，也不产生任何真实发票。
测试里的发票号 ``TEST-ONLY-0001`` 是自测假号（不是税局格式），禁止当真实数据使用。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.adapters.lemon_write_cli import LemonWriteCli as LemonCli, LemonWriteConfig as LemonCliConfig
from app.errors import AppError
from app.orchestrator.ports import ConfirmResult
from tests.skeleton_support import ORDER_TEXT, RecordingSink, frame, make_app, seed_org

TEST_INVOICE_NO = "TEST-ONLY-0001"
API_KEY = "TEST-API-KEY-DO-NOT-LEAK"


class FakeAuth:
    def __init__(self, state: str = "INVALID") -> None:
        self.state = state

    def snapshot(self) -> dict:
        return {"state": self.state}

    def require_valid(self) -> None:
        raise AssertionError("测试不应调用 require_valid")


def _cli(
    tmp_path: Path,
    runner,
    *,
    fetcher=None,
    task_file: Path | None = None,
) -> tuple[LemonCli, Path]:
    launcher = tmp_path / "launcher.exe"
    launcher.write_text("stub", encoding="utf-8")
    for name in ("runtime", "workspace", "cache"):
        (tmp_path / name).mkdir()
    task_file = task_file or (tmp_path / "lemon-task.json")
    task_file.write_text("{}", encoding="utf-8")
    config = LemonCliConfig(
        launcher=str(launcher),
        runtime_dir=str(tmp_path / "runtime"),
        workspace_dir=str(tmp_path / "workspace"),
        cache_dir=str(tmp_path / "cache"),
        target_version="0.1.10",
        api_key=API_KEY,
        timeout_seconds=5,
        throttle_seconds=0,
    )

    def _fetch(_url: str, _dest: Path) -> bytes:
        return b"%PDF-1.4 selftest"

    return LemonCli(
        config,
        runner=runner,
        fetcher=fetcher or _fetch,
        sleeper=lambda _s: None,
    ), task_file


def _runner_writing(task_file: Path, document: dict, code: int = 0, stderr: str = ""):
    calls: list[list[str]] = []

    def runner(cmd, _timeout):
        calls.append(list(cmd))
        task_file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return code, "", stderr

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _drive(app, task_file: Path) -> str:
    # S7 起「会话先绑主体」是硬前置：未绑定的群一律被 CHAT_BIND_NONE 拦下，
    # 所以这里先种主体绑定再让消息进来（原 m2 版本是先 ingest 后补绑定）。
    org_id = seed_org(app)
    result = app.gateway.ingest(frame(ORDER_TEXT))
    assert result.accepted and result.task_id
    task_id = result.task_id
    ticket = app.pipeline.issue_ticket(
        task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
    )
    app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
    app.pipeline.quote(task_id)
    app.pipeline.draft(task_id)
    app.pipeline.request_confirm(task_id)
    # draft 仍是桩；这里把 draft 产物换成真实 task_file（生产上由真实 draft 产出）
    with app.db.transaction() as tx:
        tx.execute("UPDATE invoice_task SET draft_ref = ? WHERE task_id = ?", (str(task_file), task_id))
    return task_id


def _success_document() -> dict:
    return {
        "task_status": "issued",
        "issue_result": {
            "issue_status_result": {"completed": True},
            "issue_status_response": {
                "code": 0,
                "data": {
                    "status": 1,
                    "list": [
                        {
                            "resultCode": 0,
                            "data": {"sdphm": TEST_INVOICE_NO, "kprq": "2030-06-01"},
                            "file": {
                                "pdf": "https://oss.example.local/fake.pdf?token=SHOULD-NOT-LEAK",
                                "ofd": "https://oss.example.local/fake.ofd",
                            },
                        }
                    ],
                },
            },
        },
    }


def _confirm(app, task_id: str, **kwargs):
    params = {"confirmer": "zhangsan", "confirmation": "确认开票"}
    params.update(kwargs)
    return app.pipeline.confirm_invoice(task_id, **params)


def _load(app, task_id: str) -> dict:
    with app.db.transaction() as tx:
        return app.tasks.load(tx, task_id)


def test_confirm_success_records_invoice_and_artifacts(tmp_path):
    doc = _success_document()
    task_file = tmp_path / "lemon-task.json"
    task_file.write_text("{}", encoding="utf-8")
    calls: list[list[str]] = []

    def runner(cmd, _timeout):
        calls.append(list(cmd))
        task_file.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return 0, "", ""

    submit, _ = _cli(tmp_path, runner, task_file=task_file)
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink, lemon={"allow_confirm": True}, submit=submit)
    try:
        task_id = _drive(app, task_file)
        task, reply = _confirm(app, task_id)

        assert task["state"] == "SUCCEEDED"
        assert task["invoice_no"] == TEST_INVOICE_NO
        assert task["invoice_date"] == "2030-06-01"
        assert task["submitted_at"]
        assert task["attempt"] == 1

        # PDF 已落进存档，库里只存相对路径
        assert task["pdf_path"] == f"invoice-files/{TEST_INVOICE_NO}.pdf"
        assert not Path(task["pdf_path"]).is_absolute()
        assert (app.settings.archive_path / task["pdf_path"]).is_file()
        assert len(task["pdf_sha256"]) == 64

        result = task["submit_result"]
        assert result["outcome"] == "SUCCEEDED"
        assert result["submitted"] is True
        assert result["artifacts"]["missing"] == []
        # 回执脱敏：OSS 预签名 token 不得落库
        assert "SHOULD-NOT-LEAK" not in json.dumps(result, ensure_ascii=False)
        assert "已开具" in reply.text and TEST_INVOICE_NO in reply.text

        # argv 与 legacy 一致：issue-from-output --task-file ... --confirm-preview --api-key ...
        argv = calls[0]
        assert argv[argv.index("--") + 1] == "issue-from-output"
        assert "--confirm-preview" in argv
        assert "--task-file" in argv
        assert str(task_file) in argv

        with app.db.transaction() as tx:
            actions = [row["action"] for row in app.ledger.audit_trail(tx, task_id)]
            transitions = [(r["from_state"], r["to_state"]) for r in app.tasks.transitions(tx, task_id)]
        assert "confirm.submit" in actions and "confirm.result" in actions
        assert ("AWAIT_CONFIRM", "SUBMITTING") in transitions
        assert ("SUBMITTING", "SUCCEEDED") in transitions
    finally:
        app.close()


def test_confirm_definite_failure_goes_failed_retryable(tmp_path):
    doc = {
        "task_status": "failed",
        "issue_result": {
            "issue_failed": True,
            "error_message": "购方税号校验不通过",
            "issue_status_result": {"completed": False},
            "issue_status_response": {"code": 0, "data": {"status": 0, "list": []}},
        },
    }
    runner = _runner_writing(tmp_path / "lemon-task.json", doc)
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, lemon={"allow_confirm": True}, submit=submit)
    try:
        task_id = _drive(app, task_file)
        task, reply = _confirm(app, task_id)

        assert task["state"] == "FAILED_RETRYABLE"
        assert task["last_error_code"] == "LM-REJECT"
        assert task["submit_result"]["submitted"] is False
        assert not task.get("invoice_no")
        assert "不会自动重试" in reply.text
    finally:
        app.close()


def test_confirm_timeout_goes_unknown_and_forbids_retry(tmp_path):
    def runner(_cmd, _timeout):
        return -1, "", "命令超时（5s） api_key=SECRETAPIKEY123 手机 13800138000"

    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, lemon={"allow_confirm": True}, submit=submit)
    try:
        task_id = _drive(app, task_file)
        task, reply = _confirm(app, task_id)

        assert task["state"] == "UNKNOWN"
        assert task["submit_result"]["timed_out"] is True
        assert task["submit_result"]["submitted"] is True
        assert task["last_error_code"] == "LM-TIMEOUT"
        assert "禁止再次提交" in reply.text

        # 原始回执必须脱敏后落库
        blob = json.dumps(task["submit_result"], ensure_ascii=False)
        assert "SECRETAPIKEY123" not in blob
        assert "13800138000" not in blob

        # UNKNOWN 不许自动/人工重试：只能人工对账落定
        with pytest.raises(AppError) as exc:
            _confirm(app, task_id, retry=True)
        assert exc.value.code == "CONFIRM_STATE_INVALID"

        reconciled = app.pipeline.resolve_unknown(
            task_id,
            conclusion="FAILED_FINAL",
            by="zhangsan",
            evidence="税局后台查询无此发票记录",
        )
        assert reconciled["state"] == "FAILED_FINAL"
    finally:
        app.close()


def test_confirm_rejected_when_lock_held_by_another_task(tmp_path):
    runner = _runner_writing(tmp_path / "lemon-task.json", _success_document())
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, lemon={"allow_confirm": True}, submit=submit)
    try:
        task_id = _drive(app, task_file)
        with app.db.transaction() as tx:
            tx.execute(
                "UPDATE dedup_lock SET task_id = 'other-task', expires_at = '2099-01-01T00:00:00.000+00:00'"
            )
        with pytest.raises(AppError) as exc:
            _confirm(app, task_id)
        assert exc.value.code == "CONFIRM_LOCK_HELD"
        assert _load(app, task_id)["state"] == "AWAIT_CONFIRM"
        assert runner.calls == []          # 一次都没调用 CLI
    finally:
        app.close()


def test_confirm_rejected_when_allow_confirm_is_false_by_default(tmp_path):
    runner = _runner_writing(tmp_path / "lemon-task.json", _success_document())
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, submit=submit)          # 不覆盖 lemon → 默认 false
    try:
        task_id = _drive(app, task_file)
        with pytest.raises(AppError) as exc:
            _confirm(app, task_id)
        assert exc.value.code == "CONFIRM_DISABLED"
        assert _load(app, task_id)["state"] == "AWAIT_CONFIRM"
        assert runner.calls == []
    finally:
        app.close()


def test_confirm_rejected_when_state_is_not_await_confirm(tmp_path):
    runner = _runner_writing(tmp_path / "lemon-task.json", _success_document())
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, lemon={"allow_confirm": True}, submit=submit)
    try:
        org_id = seed_org(app)
        result = app.gateway.ingest(frame(ORDER_TEXT))
        task_id = result.task_id
        ticket = app.pipeline.issue_ticket(
            task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )
        app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
        app.pipeline.quote(task_id)
        app.pipeline.draft(task_id)          # 停在 DRAFTED，未 request_confirm

        with pytest.raises(AppError) as exc:
            _confirm(app, task_id)
        assert exc.value.code == "CONFIRM_STATE_INVALID"
        assert _load(app, task_id)["state"] == "DRAFTED"
        assert runner.calls == []
    finally:
        app.close()


def test_confirm_requires_explicit_token_and_authorized_confirmer(tmp_path):
    runner = _runner_writing(tmp_path / "lemon-task.json", _success_document())
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, lemon={"allow_confirm": True}, submit=submit)
    try:
        task_id = _drive(app, task_file)
        with pytest.raises(AppError) as exc:
            _confirm(app, task_id, confirmation="确认")
        assert exc.value.code == "CONFIRM_TOKEN_MISMATCH"

        with pytest.raises(AppError) as exc:
            _confirm(app, task_id, confirmer="wangwu")
        assert exc.value.code == "CONFIRM_NOT_AUTHORIZED"

        assert _load(app, task_id)["state"] == "AWAIT_CONFIRM"
        assert runner.calls == []
    finally:
        app.close()


def test_rate_limited_42902_is_definite_failure_not_error(tmp_path):
    doc = {
        "task_status": "drafted",
        "issue_result": {
            "issue_status_result": {"completed": False},
            "issue_status_response": {"code": 42902, "data": {"list": []}},
        },
    }
    runner = _runner_writing(tmp_path / "lemon-task.json", doc, stderr="42902 重复请求过于频繁")
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, lemon={"allow_confirm": True}, submit=submit)
    try:
        task_id = _drive(app, task_file)
        task, _reply = _confirm(app, task_id)
        assert task["state"] == "FAILED_RETRYABLE"
        assert task["last_error_code"] == "LM-42902"
        assert task["submit_result"]["submitted"] is False
    finally:
        app.close()


def test_mark_unknown_from_stuck_submitting_then_reconcile(tmp_path):
    from app.clock import iso

    runner = _runner_writing(tmp_path / "lemon-task.json", _success_document())
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(tmp_path, lemon={"allow_confirm": True}, submit=submit)
    try:
        task_id = _drive(app, task_file)
        # 模拟「SUBMITTING 已落库，进程随后崩溃」：不再调用 CLI
        app.state_machine.advance(
            task_id,
            "SUBMITTING",
            event="confirm",
            by="zhangsan",
            patch={"submitted_at": iso(app.clock.now()), "remote_task_file": str(task_file)},
        )
        task = app.pipeline.mark_unknown(task_id, by="zhangsan", reason="进程崩溃，CLI 无回执")
        assert task["state"] == "UNKNOWN"
        assert task["submit_result"]["outcome"] == "UNKNOWN"
        assert task["submit_result"]["submitted"] is True

        # 对账落定必须带证据
        done = app.pipeline.resolve_unknown(
            task_id, conclusion="FAILED_FINAL", by="zhangsan", evidence="税局查询无此发票"
        )
        assert done["state"] == "FAILED_FINAL"
        assert runner.calls == []
    finally:
        app.close()


def test_confirm_enters_wait_auth_when_auth_port_says_invalid(tmp_path):
    runner = _runner_writing(tmp_path / "lemon-task.json", _success_document())
    submit, task_file = _cli(tmp_path, runner)
    app = make_app(
        tmp_path, lemon={"allow_confirm": True}, submit=submit, auth=FakeAuth("INVALID")
    )
    try:
        task_id = _drive(app, task_file)
        task, reply = _confirm(app, task_id)
        assert task["state"] == "WAIT_AUTH"
        assert task["submit_result"]["outcome"] == "NEED_AUTH"
        assert task["suspend"]["resume_deadline"]
        assert not task.get("remote_task_file")            # 未提交，契约要求为空
        assert "未提交" in reply.text
        assert runner.calls == []
    finally:
        app.close()
