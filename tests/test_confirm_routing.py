"""群内确认路由：只认发起人、二次确认、过期拒绝、状态不对拒绝。

全程 mock 子进程与假适配器：**不调用柠檬云、不产生任何真实发票**。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.adapters.lemon_write_cli import LemonWriteCli as LemonCli, LemonWriteConfig as LemonCliConfig
from app.errors import AppError
from app.gateway.confirm_route import parse_confirm_intent
from app.orchestrator.ports import ConfirmResult
from tests.skeleton_support import ORDER_TEXT, RecordingSink, frame, make_app, seed_org

TEST_INVOICE_NO = "TEST-ONLY-0001"
SECOND_ORDER = "给杭州测试贸易有限公司（税号 91330100MA2TEST01X）开一张 2000 元的数电普票，服务费"


class FakeSubmit:
    """假提交适配器：记录调用，返回一个自测用的成功回执（假发票号）。"""

    def __init__(self) -> None:
        self.calls: list = []

    def confirm(self, request):
        self.calls.append(request)
        return ConfirmResult(
            outcome="SUCCEEDED",
            submitted=True,
            invoice_no=TEST_INVOICE_NO,
            invoice_date="2030-06-01",
            message="PDF 未落地（自测）",
            missing_fields=("pdf",),
        )


def _draft_port(tmp_path: Path, check: dict | None = None):
    """真草稿适配器的 mock 子进程版：只负责产出任务文件路径。"""
    launcher = tmp_path / "launcher.exe"
    launcher.write_text("stub", encoding="utf-8")
    for name in ("runtime", "workspace", "cache"):
        (tmp_path / name).mkdir(exist_ok=True)
    task_file = tmp_path / "lemon-task.json"
    task_file.write_text("{}", encoding="utf-8")
    check_result = check or {"validation_passed": True, "validation_errors": []}

    def runner(_cmd, _timeout):
        document = {"task_status": "drafted", "check_result": check_result}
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


def _app(tmp_path: Path, *, allow_confirm: bool = True, sink=None):
    submit = FakeSubmit()
    app = make_app(
        tmp_path,
        sink=sink,
        lemon={
            "mode": "stub",
            "allow_confirm": allow_confirm,
            "workspace_dir": str(tmp_path / "lemon" / "workspace"),
        },
        draft=_draft_port(tmp_path),
        submit=submit,
    )
    return app, submit


def _new_task(app, text: str = ORDER_TEXT, msgid: str = "msg-order") -> str:
    # S7 起「会话先绑主体」是硬前置：未绑定的群一律 CHAT_BIND_NONE。
    seed_org(app)
    result = app.gateway.ingest(frame(text, msgid=msgid))
    assert result.accepted and result.task_id
    return result.task_id


def _to_await_confirm(app, task_id: str) -> None:
    ticket = app.pipeline.issue_ticket(
        task_id,
        org_id=seed_org(app),
        source="private_chat",
        issued_by="system",
        user_id="zhangsan",
    )
    app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
    app.pipeline.quote(task_id)
    app.pipeline.draft(task_id)
    app.pipeline.request_confirm(task_id)
    assert app.pipeline.state_of(task_id) == "AWAIT_CONFIRM"


def _say(app, text: str, *, msgid: str, userid: str = "zhangsan"):
    return app.gateway.ingest(dict(frame(text, msgid=msgid), userid=userid))


def _state(app, task_id: str) -> str:
    return app.pipeline.state_of(task_id)


def _intents(app) -> int:
    with app.db.transaction() as tx:
        return tx.execute("SELECT COUNT(*) AS c FROM confirm_intent").fetchone()["c"]


# --- 口令解析 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("确认开票", True),
        ("确认开票 123456", True),
        ("确认开票：abcdef", True),
        ("  确认开票  ", True),
        ("确认", False),
        ("麻烦确认开票", False),
        ("确认开票一下", False),
        ("", False),
    ],
)
def test_parse_confirm_intent(text, expected):
    assert (parse_confirm_intent(text) is not None) is expected


# --- 正常路径 ---------------------------------------------------------------


def test_first_phrase_arms_second_phrase_submits(tmp_path):
    sink = RecordingSink()
    app, submit = _app(tmp_path, sink=sink)
    try:
        task_id = _new_task(app)
        _to_await_confirm(app, task_id)

        first = _say(app, "确认开票", msgid="msg-c1")
        assert "再回复一次" in first.reply.text
        assert _state(app, task_id) == "AWAIT_CONFIRM"     # 第一句只上膛
        assert submit.calls == []
        assert _intents(app) == 1

        second = _say(app, "确认开票", msgid="msg-c2")
        assert second.reply is not None and "已开具" in second.reply.text
        assert TEST_INVOICE_NO in second.reply.text
        assert _state(app, task_id) == "SUCCEEDED"
        assert len(submit.calls) == 1
        assert _intents(app) == 0                          # 窗口已消费

        with app.db.transaction() as tx:
            actions = [row["action"] for row in app.ledger.audit_trail(tx, task_id)]
            ledger = app.ledger.by_event(tx, "msg-c2")
        assert "confirm.arm" in actions and "confirm.route" in actions
        # 确认口令是事务车道，但不会再建一个新任务
        assert ledger["lane"] == "transaction"
        assert ledger["task_id"] == task_id

        # 群里全程不出现税号
        blob = " ".join(reply.text for reply in sink.replies)
        assert "91330100MA2TEST01X" not in blob
        assert "91330100MA2ABCDE1X" not in blob
    finally:
        app.close()


def test_confirm_failure_also_replies_in_group(tmp_path):
    app, submit = _app(tmp_path)
    try:
        task_id = _new_task(app)
        _to_await_confirm(app, task_id)
        # 让提交适配器抛异常 → 适配层异常按 UNKNOWN 处理，但群里必须有话
        submit.confirm = lambda request: (_ for _ in ()).throw(RuntimeError("boom"))

        _say(app, "确认开票", msgid="msg-e1")
        reply = _say(app, "确认开票", msgid="msg-e2")
        assert reply.reply is not None and reply.reply.text
        assert _state(app, task_id) == "UNKNOWN"
        assert "禁止再次提交" in reply.reply.text
    finally:
        app.close()


# --- 拒绝路径 ---------------------------------------------------------------


def test_non_initiator_cannot_confirm(tmp_path):
    app, submit = _app(tmp_path)
    try:
        task_id = _new_task(app)
        _to_await_confirm(app, task_id)

        # lisi 在授权确认人名单里，但不是这笔任务的发起人 → 不触发
        first = _say(app, "确认开票", msgid="msg-x1", userid="lisi")
        assert "没有找到" in first.reply.text
        assert _state(app, task_id) == "AWAIT_CONFIRM"
        assert _intents(app) == 0
        assert submit.calls == []

        second = _say(app, "确认开票", msgid="msg-x2", userid="lisi")
        assert submit.calls == []
        assert _state(app, task_id) == "AWAIT_CONFIRM"
        assert TEST_INVOICE_NO not in second.reply.text
    finally:
        app.close()


def test_expired_window_is_refused(tmp_path):
    app, submit = _app(tmp_path)
    try:
        task_id = _new_task(app)
        _to_await_confirm(app, task_id)

        _say(app, "确认开票", msgid="msg-t1")
        with app.db.transaction() as tx:
            tx.execute(
                "UPDATE confirm_intent SET expire_at = '2026-12-26T00:00:00.000+00:00'"
            )

        reply = _say(app, "确认开票", msgid="msg-t2")
        assert "过期" in reply.reply.text
        assert _state(app, task_id) == "AWAIT_CONFIRM"
        assert submit.calls == []
        assert _intents(app) == 0                          # 过期即清窗口

        # 重新发起是两步，不会因为"上次那句"直接开票
        again = _say(app, "确认开票", msgid="msg-t3")
        assert "再回复一次" in again.reply.text
        assert submit.calls == []
    finally:
        app.close()


def test_confirm_refused_when_state_is_not_await_confirm(tmp_path):
    app, submit = _app(tmp_path)
    try:
        task_id = _new_task(app)
        ticket = app.pipeline.issue_ticket(
            task_id,
            org_id=seed_org(app),
            source="private_chat",
            issued_by="system",
            user_id="zhangsan",
        )
        app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
        app.pipeline.quote(task_id)
        app.pipeline.draft(task_id)                       # 停在 DRAFTED
        assert _state(app, task_id) == "DRAFTED"

        reply = _say(app, "确认开票", msgid="msg-s1")
        assert "没有找到" in reply.reply.text
        assert submit.calls == []
        assert _state(app, task_id) == "DRAFTED"
        assert _intents(app) == 0
    finally:
        app.close()


def test_draft_retreat_tells_group_what_to_fix(tmp_path):
    """草稿参数不全退回 NEED_CLARIFY 后，群里再说「确认开票」要回一句能照做的人话。"""
    app = make_app(
        tmp_path,
        lemon={"mode": "stub", "allow_confirm": True, "workspace_dir": str(tmp_path / "lemon" / "workspace")},
        draft=_draft_port(tmp_path, check={"validation_passed": False, "validation_errors": ["税率不能为空"]}),
        submit=FakeSubmit(),
    )
    try:
        task_id = _new_task(app)
        ticket = app.pipeline.issue_ticket(
            task_id, org_id=seed_org(app), source="private_chat", issued_by="system", user_id="zhangsan"
        )
        app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
        app.pipeline.quote(task_id)
        with pytest.raises(AppError) as exc:
            app.pipeline.draft(task_id)
        assert _state(app, task_id) == "NEED_CLARIFY"

        reply = _say(app, "确认开票", msgid="msg-clarify-1")
        assert reply.error_code == "CONFIRM_NEED_CLARIFY"
        assert "退回待补充" in reply.reply.text
        assert "税率不能为空" in reply.reply.text
        assert exc.value.message == reply.reply.text or "退回待补充" in exc.value.message
        assert _intents(app) == 0
    finally:
        app.close()


def test_confirm_disabled_still_replies_human_message(tmp_path):
    app, _submit = _app(tmp_path, allow_confirm=False)
    try:
        task_id = _new_task(app)
        _to_await_confirm(app, task_id)

        _say(app, "确认开票", msgid="msg-d1")
        reply = _say(app, "确认开票", msgid="msg-d2")
        assert "真开票开关未开启" in reply.reply.text
        assert _state(app, task_id) == "AWAIT_CONFIRM"
    finally:
        app.close()


def test_multiple_awaiting_tasks_require_tail_number(tmp_path):
    app, submit = _app(tmp_path)
    try:
        first_task = _new_task(app, ORDER_TEXT, msgid="msg-m1")
        second_task = _new_task(app, SECOND_ORDER, msgid="msg-m2")
        _to_await_confirm(app, first_task)
        _to_await_confirm(app, second_task)

        ambiguous = _say(app, "确认开票", msgid="msg-m3")
        assert "笔待确认" in ambiguous.reply.text
        assert _intents(app) == 0
        assert submit.calls == []

        tail = second_task[-6:]
        armed = _say(app, f"确认开票 {tail}", msgid="msg-m4")
        assert "再回复一次" in armed.reply.text

        done = _say(app, f"确认开票 {tail}", msgid="msg-m5")
        assert "已开具" in done.reply.text
        assert _state(app, second_task) == "SUCCEEDED"
        assert _state(app, first_task) == "AWAIT_CONFIRM"   # 另一笔不受影响
        assert len(submit.calls) == 1
    finally:
        app.close()


def test_confirm_phrase_does_not_create_new_task(tmp_path):
    app, submit = _app(tmp_path)
    try:
        reply = _say(app, "确认开票", msgid="msg-n1")
        assert "没有找到" in reply.reply.text
        with app.db.transaction() as tx:
            count = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
            ledger = app.ledger.by_event(tx, "msg-n1")
        assert count == 0
        assert ledger["lane"] == "transaction"
        assert submit.calls == []
    finally:
        app.close()
