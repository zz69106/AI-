"""库结构与库级强制：state 只读、org_id 不可变、凭证唯一、终态冻结。"""

from __future__ import annotations

import sqlite3

import pytest

from app.clock import iso
from app.gateway.session import build_event
from app.orchestrator.slots import InvoiceExtraction
from tests.skeleton_support import ORDER_TEXT, clock, frame, make_app, seed_org

EXPECTED_TABLES = {
    "schema_migrations",
    "msg_ledger",
    "invoice_task",
    "state_transition",
    "org_select_ticket",
    "dedup_lock",
    "pending_notify",
    "archive_object",
    "audit_event",
    "backup_run",
    "health_snapshot",
    "org_catalog",
    "staff_org_grant",
    "conversations",
    "config_change",
    "auth_state_snapshot",
    "runtime_flag",
}


def _start_task(app):
    event = build_event(frame(ORDER_TEXT), now=iso(clock().now()))
    return app.pipeline.start(
        event,
        extraction=InvoiceExtraction(
            buyer_name="杭州测试贸易有限公司",
            buyer_tax_no="91330100MA2TEST01X",
            amount_with_tax=100000,
            invoice_type="数电普票",
            item_name="服务费",
            buyer_verified=True,
        ),
    )


def test_migration_creates_expected_tables_and_seeds_flags(tmp_path):
    app = make_app(tmp_path)
    try:
        with app.db.transaction() as tx:
            tables = {row["name"] for row in tx.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            flags = {row["name"]: row["value"] for row in tx.execute("SELECT name, value FROM runtime_flag")}
        assert EXPECTED_TABLES <= tables
        assert flags["accept_new_orders"] == "1"
        assert flags["backup_enforced"] == "0"
    finally:
        app.close()


def test_state_cannot_be_updated_outside_state_machine(tmp_path):
    app = make_app(tmp_path)
    try:
        task = _start_task(app)
        with pytest.raises(sqlite3.IntegrityError) as excinfo:
            with app.db.transaction() as tx:
                tx.execute("UPDATE invoice_task SET state = 'SUCCEEDED' WHERE task_id = ?", (task["task_id"],))
        assert "INV-STATE-GUARD" in str(excinfo.value)
    finally:
        app.close()


def test_org_id_is_immutable_after_binding(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = _start_task(app)
        ticket = app.pipeline.issue_ticket(
            task["task_id"], org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )
        app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")

        with pytest.raises(sqlite3.IntegrityError) as excinfo:
            with app.db.transaction() as tx:
                tx.execute("UPDATE invoice_task SET org_id = 'org-2' WHERE task_id = ?", (task["task_id"],))
        assert "INV-ORG-IMMUTABLE" in str(excinfo.value)
    finally:
        app.close()


def test_only_one_issued_ticket_per_task_ref(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = _start_task(app)
        app.pipeline.issue_ticket(
            task["task_id"], org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )
        app.pipeline.issue_ticket(
            task["task_id"], org_id=org_id, source="local_page", issued_by="ops", user_id="zhangsan"
        )
        with app.db.transaction() as tx:
            issued = tx.execute(
                "SELECT COUNT(*) AS c FROM org_select_ticket WHERE task_ref = ? AND state = 'issued'",
                (task["task_id"],),
            ).fetchone()["c"]
            counts = [row["reissue_count"] for row in tx.execute(
                "SELECT reissue_count FROM org_select_ticket WHERE task_ref = ? ORDER BY reissue_count",
                (task["task_id"],),
            )]
        assert issued == 1
        assert counts == [0, 1]
    finally:
        app.close()


def test_ticket_redeem_is_atomic(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = _start_task(app)
        ticket = app.pipeline.issue_ticket(
            task["task_id"], org_id=org_id, source="local_page", issued_by="ops", user_id="zhangsan"
        )
        with app.db.transaction() as tx:
            first = app.tickets.redeem(
                tx,
                ticket["ticket_id"],
                redeemed_by="zhangsan",
                redeem_mode="self",
                proxy_reason=None,
                now=iso(clock().now()),
            )
        with app.db.transaction() as tx:
            second = app.tickets.redeem(
                tx,
                ticket["ticket_id"],
                redeemed_by="zhangsan",
                redeem_mode="self",
                proxy_reason=None,
                now=iso(clock().now()),
            )
        assert first is True
        assert second is False
    finally:
        app.close()


def test_json_columns_roundtrip_contract_document(tmp_path):
    app = make_app(tmp_path)
    try:
        task = _start_task(app)
        assert isinstance(task["items"], list) and task["items"][0]["line_no"] == 1
        assert task["state_history"][-1]["state"] == "NEED_ORG"
        assert "org_pending" in task and task["org_id"] is None
        assert task["terminal_at"] is None
        # 仓储读回后仍是契约可校验的文档
        from contracts.validator import validate

        with app.db.transaction() as tx:
            reloaded = app.tasks.load(tx, task["task_id"])
        validate(reloaded)
    finally:
        app.close()
