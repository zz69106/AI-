"""真实 draft（草稿）生成：成功 / 参数不全 / 客户不存在 / CLI 故障 / 幂等。

全程 mock 子进程：**不调用柠檬云、不生成任何真实发票**。
任务文件与发票号都是自测假数据（``TEST-ONLY-*``），禁止当真实数据使用。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.adapters.lemon_write_cli import LemonWriteCli as LemonCli, LemonWriteConfig as LemonCliConfig
from app.errors import AppError
from app.orchestrator.ports import DraftResult
from tests.skeleton_support import ORDER_TEXT, frame, make_app, seed_org

API_KEY = "TEST-API-KEY-DO-NOT-LEAK"


def _cli(tmp_path: Path, runner) -> LemonCli:
    launcher = tmp_path / "launcher.exe"
    launcher.write_text("stub", encoding="utf-8")
    for name in ("runtime", "workspace", "cache"):
        (tmp_path / name).mkdir(exist_ok=True)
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
    return LemonCli(config, runner=runner, sleeper=lambda _s: None)


def _runner(task_file: Path, check: dict, *, code: int = 0, stderr: str = ""):
    calls: list[list[str]] = []

    def runner(cmd, _timeout):
        calls.append(list(cmd))
        document = {"task_status": "drafted", "check_result": check}
        task_file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        stdout = json.dumps(document, ensure_ascii=False) + f"\n任务状态已保存到 {task_file}\n"
        return code, stdout, stderr

    runner.calls = calls  # type: ignore[attr-defined]
    return runner


def _passed_check() -> dict:
    return {
        "validation_passed": True,
        "validation_errors": [],
        "invoice_preview_markdown": "# 发票预览\n购方：杭州测试贸易有限公司\n价税合计：1000.00",
    }


def _app(tmp_path: Path, drafter):
    return make_app(
        tmp_path,
        lemon={"mode": "stub", "workspace_dir": str(tmp_path / "lemon" / "workspace")},
        draft=drafter,
    )


def _drive_to_quoted(app) -> str:
    # S7 起「会话先绑主体」是硬前置：未绑定的群一律 CHAT_BIND_NONE，
    # 所以先种主体绑定再让消息进来。
    org_id = seed_org(app)
    result = app.gateway.ingest(frame(ORDER_TEXT))
    assert result.accepted and result.task_id
    task_id = result.task_id
    ticket = app.pipeline.issue_ticket(
        task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
    )
    app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
    app.pipeline.quote(task_id)
    assert app.pipeline.state_of(task_id) == "QUOTED"
    return task_id


def _load(app, task_id: str) -> dict:
    with app.db.transaction() as tx:
        return app.tasks.load(tx, task_id)


def test_draft_success_writes_task_file_and_stores_summary_only(tmp_path):
    task_file = tmp_path / "lemon-task.json"
    runner = _runner(task_file, _passed_check())
    drafter = _cli(tmp_path, runner)
    app = _app(tmp_path, drafter)
    try:
        task_id = _drive_to_quoted(app)
        task = app.pipeline.draft(task_id)

        assert task["state"] == "DRAFTED"
        assert task["draft_ref"] == str(task_file)
        # 契约：有 draft_ref 不算已提交
        assert not task.get("remote_task_file")

        result = task["draft_result"]
        assert result["outcome"] == "DRAFTED"
        assert result["validation_passed"] is True
        assert result["task_file"] == str(task_file)
        assert len(result["request_hash"]) == 64
        # 只存摘要：预览正文（含购方名称/金额）不入库
        blob = json.dumps(result, ensure_ascii=False)
        assert "杭州测试贸易有限公司" not in blob
        assert "发票预览" not in blob
        assert API_KEY not in blob

        # argv 与 legacy 一致：issue-batch-invoice-info-check --input <file> --pretty --api-key <key>
        argv = runner.calls[0]
        assert argv[argv.index("--") + 1] == "issue-batch-invoice-info-check"
        assert "--input" in argv and "--pretty" in argv
        assert API_KEY in argv                      # 只在进程参数里，不落库

        # 入参文件按 task_id 固定命名，且槽位映射正确
        input_path = Path(argv[argv.index("--input") + 1])
        assert input_path.name == f"draft-input-{task_id}.json"
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        assert payload["uscc"] == "91330100MA2ABCDE1X"
        invoice = payload["invoices"][0]
        assert invoice["invoiceType"] == "普通发票"
        assert invoice["purchaserInfo"]["uscc"] == "91330100MA2TEST01X"
        assert invoice["details"][0]["taxInclusiveAmount"] == "1000.00"
        assert invoice["details"][0]["taxRate"] == "6%"
    finally:
        app.close()


def test_draft_same_task_twice_reuses_single_task_file(tmp_path):
    task_file = tmp_path / "lemon-task.json"
    runner = _runner(task_file, _passed_check())
    app = _app(tmp_path, _cli(tmp_path, runner))
    try:
        task_id = _drive_to_quoted(app)
        first = app.pipeline.draft(task_id)
        second = app.pipeline.draft(task_id)          # 已 DRAFTED → 幂等直接返回

        assert first["draft_ref"] == second["draft_ref"]
        assert len(runner.calls) == 1                 # 只调了一次 CLI
        workspace = tmp_path / "lemon" / "workspace"
        assert len(list(workspace.glob("draft-input-*.json"))) == 1
    finally:
        app.close()


def test_draft_retry_after_cli_failure_reuses_input_file_and_can_succeed(tmp_path):
    task_file = tmp_path / "lemon-task.json"
    calls: list[list[str]] = []

    def runner(cmd, _timeout):
        calls.append(list(cmd))
        if len(calls) == 1:
            return -1, "", "命令超时（5s）"
        document = {"task_status": "drafted", "check_result": _passed_check()}
        task_file.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return 0, json.dumps(document, ensure_ascii=False) + f"\n任务状态已保存到 {task_file}\n", ""

    app = _app(tmp_path, _cli(tmp_path, runner))
    try:
        task_id = _drive_to_quoted(app)
        with pytest.raises(AppError) as exc:
            app.pipeline.draft(task_id)
        assert exc.value.code == "LM-TIMEOUT"
        assert exc.value.detail["retryable"] is True
        failed = _load(app, task_id)
        assert failed["state"] == "QUOTED"            # 失败不迁移状态
        assert failed["last_error_code"] == "LM-TIMEOUT"
        assert failed["draft_result"]["outcome"] == "CLI_FAILURE"

        task = app.pipeline.draft(task_id)            # 原样重试
        assert task["state"] == "DRAFTED"
        assert task.get("last_error_code") is None     # 成功后清空错误码
        assert len(calls) == 2
        assert len(list((tmp_path / "lemon" / "workspace").glob("draft-input-*.json"))) == 1
    finally:
        app.close()


def test_draft_validation_failure_retreats_to_need_clarify(tmp_path):
    """参数不全：确定失败，退回 NEED_CLARIFY 等改口径（v1.1 新增的 QUOTED → NEED_CLARIFY）。"""
    check = {
        "validation_passed": False,
        "validation_errors": ["税率不能为空", "明细金额合计与价税合计不一致"],
    }
    runner = _runner(tmp_path / "lemon-task.json", check)
    app = _app(tmp_path, _cli(tmp_path, runner))
    try:
        task_id = _drive_to_quoted(app)
        with pytest.raises(AppError) as exc:
            app.pipeline.draft(task_id)

        assert exc.value.code == "LM-DPARAM"
        assert exc.value.detail["retryable"] is False
        assert exc.value.detail["state"] == "NEED_CLARIFY"
        # 群里能直接念的一句人话，而不是 CLI 原始报文
        assert "退回待补充" in exc.value.message
        task = _load(app, task_id)
        assert task["state"] == "NEED_CLARIFY"
        assert task["last_error_code"] == "LM-DPARAM"
        assert task["draft_result"]["retryable"] is False
        assert not task["draft_result"]["validation_passed"]
        assert task["draft_result"]["validation_errors"][0] == "税率不能为空"
        assert not task.get("draft_ref")

        # 退回动作必须是一次真正的状态迁移（可追溯），并且留了原因
        with app.db.transaction() as tx:
            rows = tx.execute(
                "SELECT from_state, to_state, event, reason FROM state_transition "
                "WHERE task_id = ? ORDER BY seq",
                (task_id,),
            ).fetchall()
            actions = [row["action"] for row in app.ledger.audit_trail(tx, task_id)]
        assert (rows[-1]["from_state"], rows[-1]["to_state"]) == ("QUOTED", "NEED_CLARIFY")
        assert rows[-1]["event"] == "draft_clarify"
        assert "draft_incomplete" in rows[-1]["reason"]
        assert "task.transition" in actions
    finally:
        app.close()


def test_draft_buyer_not_found_is_definite_failure(tmp_path):
    check = {
        "validation_passed": False,
        "validation_errors": ["购方企业不存在：未查询到购买方信息"],
    }
    runner = _runner(tmp_path / "lemon-task.json", check)
    app = _app(tmp_path, _cli(tmp_path, runner))
    try:
        task_id = _drive_to_quoted(app)
        with pytest.raises(AppError) as exc:
            app.pipeline.draft(task_id)
        assert exc.value.code == "LM-DBUYER"
        assert exc.value.detail["retryable"] is False
        task = _load(app, task_id)
        assert task["draft_result"]["outcome"] == "BUYER_NOT_FOUND"
        # 客户不存在同样退回澄清，而不是停在 QUOTED 只写 last_error_code
        assert task["state"] == "NEED_CLARIFY"
        assert "查不到这个购方" in exc.value.message
    finally:
        app.close()


def test_draft_rate_limited_is_retryable(tmp_path):
    runner = _runner(tmp_path / "lemon-task.json", _passed_check(), stderr="42902 重复请求过于频繁")
    app = _app(tmp_path, _cli(tmp_path, runner))
    try:
        task_id = _drive_to_quoted(app)
        with pytest.raises(AppError) as exc:
            app.pipeline.draft(task_id)
        assert exc.value.code == "LM-42902"
        assert exc.value.detail["retryable"] is True
        assert _load(app, task_id)["state"] == "QUOTED"
    finally:
        app.close()


def test_draft_stub_mode_keeps_current_behaviour(tmp_path):
    """lemon.mode=stub：不装真适配器，产出 STUB-D-… 且不落任务文件（confirm 仍会安全拒绝）。"""
    app = make_app(tmp_path, lemon={"mode": "stub"})
    try:
        task_id = _drive_to_quoted(app)
        task = app.pipeline.draft(task_id)
        assert task["state"] == "DRAFTED"
        assert task["draft_ref"].startswith("STUB-D-")
        assert task["draft_result"]["outcome"] == "DRAFTED"
        assert not task["draft_result"]["task_file"]
        assert not list(tmp_path.glob("draft-input-*.json"))
    finally:
        app.close()


def test_mode_real_without_cli_config_refuses_to_boot(tmp_path):
    with pytest.raises(AppError) as exc:
        make_app(tmp_path, lemon={"mode": "real"})
    assert exc.value.code == "CFG-5002"


def test_mode_real_wires_cli_adapter_even_when_allow_confirm_is_false(tmp_path, monkeypatch):
    """mode=real 且配置齐全 → 启动装配真 CLI 适配器（草稿不再走桩）；启动失败按 CLI 故障处理。

    集成后 ``lemon.mode=real`` 会**同时**把只读工具（S4）切到真 CLI，那是另一条链路的测试对象；
    这里只验证写侧草稿适配器的装配，所以把只读工具固定为桩，避免把两件事混在一个用例里。
    """
    from app.adapters.invoice_tools_stub import StubInvoiceTools

    monkeypatch.setattr(
        "app.main.build_invoice_tools", lambda settings, provider: StubInvoiceTools(tax_rate=0.06)
    )
    launcher = tmp_path / "launcher.exe"
    launcher.write_text("not-a-real-exe", encoding="utf-8")
    monkeypatch.setenv("INVOICE_SECRET_LEMON_API_KEY", "TEST-KEY")
    app = make_app(
        tmp_path,
        lemon={
            "mode": "real",
            "allow_confirm": False,
            "launcher_path": str(launcher),
            "api_key_ref": "lemon.api_key",
        },
        allow_env_secrets=True,
    )
    try:
        task_id = _drive_to_quoted(app)
        with pytest.raises(AppError) as exc:
            app.pipeline.draft(task_id)
        # 桩不会报这个：说明真的去调 CLI 了（启动失败 → 可重试的 CLI 故障）
        assert exc.value.code == "LM-LAUNCH"
        assert exc.value.detail["retryable"] is True
        result = _load(app, task_id)["draft_result"]
        assert result["outcome"] == "CLI_FAILURE"
        assert not result["task_file"]
        assert _load(app, task_id)["state"] == "QUOTED"
    finally:
        app.close()


def test_draft_rejects_wrong_state(tmp_path):
    app = make_app(tmp_path, lemon={"mode": "stub"})
    try:
        seed_org(app)  # S7：先绑主体，消息才会被受理（否则 CHAT_BIND_NONE 不建任务）
        result = app.gateway.ingest(frame(ORDER_TEXT))
        task_id = result.task_id
        with pytest.raises(AppError) as exc:
            app.pipeline.draft(task_id)               # 还停在 NEED_ORG
        assert exc.value.code == "DRAFT_STATE_INVALID"
    finally:
        app.close()


def test_draft_result_rejects_unknown_outcome():
    with pytest.raises(ValueError):
        DraftResult(outcome="WHATEVER")
