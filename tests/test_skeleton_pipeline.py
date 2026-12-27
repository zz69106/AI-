"""最小可运行链路：假消息 → 状态落库 → 待确认；以及状态机的硬约束。"""

from __future__ import annotations

import sqlite3

import pytest

from app.clock import iso
from app.errors import AppError
from tests.skeleton_support import (
    ORDER_TEXT,
    RecordingSink,
    clock,
    frame,
    make_app,
    seed_org,
)


def _drive_to_confirm(app, org_id: str) -> tuple[str, dict]:
    result = app.gateway.ingest(frame(ORDER_TEXT))
    assert result.accepted and result.task_id
    task_id = result.task_id
    ticket = app.pipeline.issue_ticket(
        task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
    )
    app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
    app.pipeline.quote(task_id)
    app.pipeline.draft(task_id)
    task, reply = app.pipeline.request_confirm(task_id)
    return task_id, {"task": task, "reply": reply, "ticket": ticket}


def test_fake_message_walks_to_await_confirm_and_persists(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        org_id = seed_org(app)
        task_id, extra = _drive_to_confirm(app, org_id)

        with app.db.transaction() as tx:
            task = app.tasks.load(tx, task_id)
            transitions = app.tasks.transitions(tx, task_id)
            audits = app.ledger.audit_trail(tx, task_id)

        assert task["state"] == "AWAIT_CONFIRM"
        assert task["org_id"] == org_id
        assert task["org_source"] == "private_chat"
        assert task["seller_name"] == "杭州示例科技有限公司"
        assert task["quote_id"].startswith("STUB-Q-")
        assert task["draft_ref"].startswith("STUB-D-")
        assert task["lock_key"] and len(task["lock_key"]) == 64

        path = [(row["from_state"], row["to_state"]) for row in transitions]
        assert path == [
            (None, "RECEIVED"),
            ("RECEIVED", "PARSED"),
            ("PARSED", "NEED_ORG"),
            ("NEED_ORG", "PARSED"),
            ("PARSED", "QUOTED"),
            ("QUOTED", "DRAFTED"),
            ("DRAFTED", "AWAIT_CONFIRM"),
        ]
        assert all(row["applied"] == 1 for row in transitions)

        actions = [row["action"] for row in audits]
        assert actions.count("task.transition") == 4     # 前 3 步由 task.create 一次性记录
        assert "task.create" in actions
        assert "ticket.issue" in actions
        assert "ticket.redeem" in actions

        assert "待确认" in extra["reply"].text
        assert "1000.00 元" in extra["reply"].text
        assert "杭州*" in extra["reply"].text          # 买方名称掩码（不全量进群）
        assert sink.replies and "主体待定" in sink.replies[-1].text
    finally:
        app.close()


def test_duplicate_event_produces_single_task_and_single_reply(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        seed_org(app)
        first = app.gateway.ingest(frame(ORDER_TEXT, msgid="msg-dup"))
        second = app.gateway.ingest(frame(ORDER_TEXT, msgid="msg-dup"))

        assert first.accepted and first.task_id
        assert second.duplicate is True and second.task_id is None
        with app.db.transaction() as tx:
            count = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
            ledger = tx.execute("SELECT COUNT(*) AS c FROM msg_ledger").fetchone()["c"]
        assert (count, ledger) == (1, 1)
        assert len(sink.replies) == 1
    finally:
        app.close()


def test_non_text_rejected_and_single_chat_enters_parsing(tmp_path):
    app = make_app(tmp_path)
    try:
        image = app.gateway.ingest(frame("", msgid="msg-image", msgtype="image"))
        # 单聊不再按 GW-001 拒收：进入解析后因为没有单聊主体绑定，才被 CHAT_BIND_NONE 拦下。
        single = app.gateway.ingest(frame(ORDER_TEXT, msgid="msg-single", chattype="single"))

        assert image.accepted is False and image.error_code == "SESSION_MSG_TYPE_REJECTED"
        assert single.accepted is False and single.error_code == "CHAT_BIND_NONE"
        with app.db.transaction() as tx:
            rows = {
                row["event_id"]: row
                for row in tx.execute("SELECT event_id, decision, decision_code, lane FROM msg_ledger")
            }
            tasks = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
        assert rows["msg-image"]["decision"] == "rejected"
        assert rows["msg-image"]["lane"] is None
        assert rows["msg-single"]["lane"] == "transaction"
        assert rows["msg-single"]["decision_code"] == "CHAT_BIND_NONE"
        assert tasks == 0
    finally:
        app.close()


def test_chat_lane_creates_no_task_and_no_lock(tmp_path):
    app = make_app(tmp_path)
    try:
        result = app.gateway.ingest(frame("这个月开了几张发票？", msgid="msg-chat"))
        assert result.accepted and result.lane == "chat"
        assert result.task_id is None
        with app.db.transaction() as tx:
            tasks = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
            locks = tx.execute("SELECT COUNT(*) AS c FROM dedup_lock").fetchone()["c"]
            ledger = app.ledger.by_event(tx, "msg-chat")
        assert tasks == 0 and locks == 0
        assert ledger["text"] is None and ledger["text_sha256"]
    finally:
        app.close()


def test_same_amount_second_task_hits_duplicate_lock(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        first = app.gateway.ingest(frame(ORDER_TEXT, msgid="msg-a"))
        ticket_a = app.pipeline.issue_ticket(
            first.task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )
        app.pipeline.redeem_ticket(ticket_a["ticket_id"], redeemed_by="zhangsan")

        second = app.gateway.ingest(frame(ORDER_TEXT, msgid="msg-b"))
        ticket_b = app.pipeline.issue_ticket(
            second.task_id, org_id=org_id, source="private_chat", issued_by="lisi", user_id="lisi"
        )
        with pytest.raises(AppError) as excinfo:
            app.pipeline.redeem_ticket(ticket_b["ticket_id"], redeemed_by="lisi")
        assert excinfo.value.code == "INV-3001"

        # 失败的兑换整体回滚：票仍是 issued、任务仍停在 NEED_ORG
        with app.db.transaction() as tx:
            ticket_row = app.tickets.load(tx, ticket_b["ticket_id"])
            task_row = app.tasks.load(tx, second.task_id)
        assert ticket_row["state"] == "issued"
        assert task_row["state"] == "NEED_ORG"
        assert task_row["org_id"] is None
    finally:
        app.close()


def test_unknown_is_not_terminal_and_needs_manual_reconcile(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task_id, _ = _drive_to_confirm(app, org_id)

        app.state_machine.advance(task_id, "SUBMITTING", event="confirm", by="zhangsan")
        app.state_machine.advance(
            task_id,
            "UNKNOWN",
            event="no_receipt",
            by="system",
            patch={"remote_task_file": "RTF-0001", "remote_request_id": "req-1"},
        )

        with pytest.raises(AppError) as excinfo:
            app.state_machine.advance(task_id, "SUCCEEDED", event="auto", by="system")
        assert excinfo.value.code == "UNKNOWN_RECONCILE_REQUIRED"

        task = app.pipeline.resolve_unknown(
            task_id, conclusion="SUCCEEDED", by="zhangsan", evidence="税局查询截图#2026-12-27"
        )
        assert task["state"] == "SUCCEEDED"
        assert task["terminal_at"] is not None
        assert task["reconcile"]["by"] == "zhangsan"

        # 终态之间不可互转
        with pytest.raises(AppError):
            app.state_machine.advance(task_id, "CANCELLED", event="withdraw", by="zhangsan")

        # 终态列冻结：改业务列被触发器拦截
        with pytest.raises(sqlite3.IntegrityError) as excinfo:
            with app.db.transaction() as tx:
                tx.execute("UPDATE invoice_task SET buyer_name = '别家' WHERE task_id = ?", (task_id,))
        assert "INV-TERMINAL-FIELD-LOCKED" in str(excinfo.value)

        # 终态后允许补产物路径与存档状态
        with app.db.transaction() as tx:
            tx.execute(
                "UPDATE invoice_task SET pdf_path = ?, pdf_sha256 = ?, archive_state = 'ARCHIVED', updated_at = ?"
                " WHERE task_id = ?",
                ("2026/invoices/x.pdf", "a" * 64, iso(clock().now()), task_id),
            )
    finally:
        app.close()


def test_amount_over_limit_is_rejected_before_task(tmp_path):
    app = make_app(tmp_path)
    try:
        seed_org(app)
        text = "给杭州测试贸易有限公司（税号 91330100MA2TEST01X）开一张 9999999 元的数电普票"
        result = app.gateway.ingest(frame(text, msgid="msg-over"))
        assert result.error_code == "INV-2002"
        with app.db.transaction() as tx:
            tasks = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
        assert tasks == 0
    finally:
        app.close()
