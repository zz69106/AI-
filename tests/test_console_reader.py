"""看板只读查询：看板分组、待办、台账、备份健康、审计。"""

from __future__ import annotations

import sqlite3

import pytest

from app.console.reader import REQUIRED_STATES
from app.domain.states import ALL_STATES
from tests.console_support import (
    Client,
    need_org_task,
    start_console,
    succeeded_task,
    unknown_task,
)
from tests.skeleton_support import make_app, seed_org


def _prepare(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    need_org = need_org_task(app, amount=900)
    unknown = unknown_task(app, org_id, amount=1200)
    archived = succeeded_task(
        app, org_id, msgid="msg-console-ok", amount=1000, invoice_no="SYNTH-C-1"
    )
    pending = succeeded_task(
        app,
        org_id,
        msgid="msg-console-pending",
        amount=1001,
        invoice_no="SYNTH-C-2",
        archive=False,
    )
    return app, {
        "need_org": need_org,
        "unknown": unknown,
        "archived": archived,
        "pending": pending,
    }


def test_board_groups_all_states_and_includes_required_four(tmp_path):
    app, tasks = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        status, _, payload = client.get("/api/board")
        assert status == 200

        states = {group["state"]: group for group in payload["states"]}
        assert list(states) == list(ALL_STATES)
        for state in REQUIRED_STATES:
            assert state in states and "tasks" in states[state]

        assert states["NEED_ORG"]["count"] == 1
        assert states["UNKNOWN"]["count"] == 1
        assert states["SUCCEEDED"]["count"] == 2
        assert states["WAIT_AUTH"]["count"] == 0

        item = states["NEED_ORG"]["tasks"][0]
        assert item["task_id"] == tasks["need_org"]["task_id"]
        assert item["state_since"] and item["age_seconds"] >= 0
        assert item["amount_display"].endswith("元")
        assert item["task_tail6"] == tasks["need_org"]["task_id"][-6:]
        assert "杭州测试贸易有限公司" not in item["buyer_name"]      # 列表脱敏
    finally:
        server.stop()
        app.close()


def test_board_is_empty_but_complete_on_fresh_database(tmp_path):
    app = make_app(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        status, _, board = client.get("/api/board")
        assert status == 200
        assert {group["state"] for group in board["states"]} == set(ALL_STATES)
        assert all(group["count"] == 0 and group["tasks"] == [] for group in board["states"])

        status, _, todo = client.get("/api/todo")
        assert status == 200
        assert [group["key"] for group in todo["groups"]] == [
            "need_org",
            "wait_auth",
            "unknown",
            "backfill",
        ]
        assert todo["total"] == 0
    finally:
        server.stop()
        app.close()


def test_todo_queue_covers_four_human_categories(tmp_path):
    app, tasks = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        status, _, payload = client.get("/api/todo")
        assert status == 200
        groups = {group["key"]: group for group in payload["groups"]}

        assert [item["task_id"] for item in groups["need_org"]["items"]] == [tasks["need_org"]["task_id"]]
        assert groups["wait_auth"]["items"] == []
        assert [item["task_id"] for item in groups["unknown"]["items"]] == [tasks["unknown"]["task_id"]]
        assert [item["task_id"] for item in groups["backfill"]["items"]] == [tasks["pending"]["task_id"]]
        assert groups["unknown"]["items"][0]["actions"] == ["reconcile_unknown"]
        assert groups["backfill"]["items"][0]["actions"] == ["backfill"]
        assert groups["need_org"]["items"][0]["expire_at"]
        assert payload["total"] == 3
    finally:
        server.stop()
        app.close()


def test_ledger_filters_by_state_and_time(tmp_path):
    app, tasks = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        status, _, payload = client.get("/api/tasks?state=SUCCEEDED")
        assert status == 200
        assert payload["total"] == 2
        assert {item["state"] for item in payload["items"]} == {"SUCCEEDED"}
        assert {item["task_id"] for item in payload["items"]} == {
            tasks["archived"]["task_id"],
            tasks["pending"]["task_id"],
        }

        status, _, payload = client.get("/api/tasks?state=NEED_ORG,UNKNOWN")
        assert payload["total"] == 2

        status, _, payload = client.get("/api/tasks?since=2026-12-27&until=2026-12-27")
        assert payload["total"] == 4

        status, _, payload = client.get("/api/tasks?since=2026-12-28")
        assert payload["total"] == 0

        status, _, payload = client.get("/api/tasks?limit=1")
        assert status == 200 and len(payload["items"]) == 1 and payload["total"] == 4

        status, _, payload = client.get("/api/tasks?state=NOPE")
        assert status == 400
        status, _, payload = client.get("/api/tasks?since=yesterday")
        assert status == 400
    finally:
        server.stop()
        app.close()


def test_task_detail_shows_full_fields_and_history(tmp_path):
    app, tasks = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        task_id = tasks["archived"]["task_id"]
        status, _, payload = client.get(f"/api/tasks/{task_id}")
        assert status == 200
        task = payload["task"]
        assert task["task_id"] == task_id
        assert task["buyer_name"] == "杭州测试贸易有限公司"
        assert task["buyer_tax_no"] == "91330100MA2TEST01X"
        assert task["state"] == "SUCCEEDED"
        assert payload["transitions"] and payload["transitions"][0]["to_state"] == "RECEIVED"
        assert [obj["kind"] for obj in payload["archive_objects"]] == ["pdf"]
        assert "lock_key" not in task

        status, _, payload = client.get("/api/tasks/not-exist")
        assert status == 404
    finally:
        server.stop()
        app.close()


def test_health_reports_backup_and_disk(tmp_path):
    app, _ = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        status, _, payload = client.get("/api/health")
        assert status == 200
        assert payload["last_backup"] is None
        assert payload["last_verified_readable_at"] is None
        assert payload["backup_stage"] == "frozen"
        assert len(payload["disks"]) == 2
        assert all(disk["free_pct"] is not None for disk in payload["disks"])
        assert any(str(alert["code"]).startswith("BACKUP") for alert in payload["alerts"])
        assert payload["runtime_flags"]["backup_enforced"] == "0"
        assert payload["recent_backup_runs"] == []
    finally:
        server.stop()
        app.close()


def test_audit_query_by_task_action_and_time(tmp_path):
    app, tasks = _prepare(tmp_path)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        task_id = tasks["archived"]["task_id"]

        status, _, payload = client.get(f"/api/audit?task_id={task_id}")
        assert status == 200
        assert payload["total"] >= 1
        assert all(item["task_id"] == task_id for item in payload["items"])
        actions = {item["action"] for item in payload["items"]}
        assert "task.create" in actions and "archive.write" in actions

        status, _, payload = client.get("/api/audit?action=archive.write")
        assert payload["total"] == 1
        assert payload["items"][0]["action"] == "archive.write"
        assert payload["items"][0]["detail"]

        status, _, payload = client.get("/api/audit?since=2027-01-01")
        assert payload["total"] == 0

        status, _, payload = client.get("/api/audit/actions")
        assert status == 200
        assert "task.create" in {item["action"] for item in payload["items"]}
    finally:
        server.stop()
        app.close()


def test_reader_connection_is_read_only(tmp_path):
    app, _ = _prepare(tmp_path)
    server = start_console(app)
    try:
        with server.reader._conn() as conn:
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO runtime_flag (name, value, updated_at, updated_by)"
                             " VALUES ('x', '1', 'now', 'test')")
    finally:
        server.stop()
        app.close()


def test_get_endpoints_do_not_write(tmp_path):
    app, _ = _prepare(tmp_path)
    server = start_console(app)
    try:
        with app.db.transaction() as tx:
            before = tx.execute("SELECT COUNT(*) AS n FROM audit_event").fetchone()["n"]
        client = Client(server)
        client.login()
        for path in ("/api/board", "/api/todo", "/api/tasks", "/api/health", "/api/audit", "/api/meta"):
            assert client.get(path)[0] == 200
        with app.db.transaction() as tx:
            after = tx.execute("SELECT COUNT(*) AS n FROM audit_event").fetchone()["n"]
        assert after == before
    finally:
        server.stop()
        app.close()


def test_spa_is_self_contained_and_has_five_sections():
    """单页应用不引外部资源（本机可能没外网），且五个区块入口都在。"""
    from app.console.spa import PAGE_HTML

    lowered = PAGE_HTML.lower()
    assert "<script src" not in lowered
    assert "<link" not in lowered
    assert "http://" not in lowered.replace("http://127.0.0.1", "")
    assert "https://" not in lowered

    for label in ("任务看板", "待办队列", "台账", "备份健康", "审计查询"):
        assert label in PAGE_HTML
    for action in ("重发 PDF", "重生成短链", "确认对账", "补录产物"):
        assert action in PAGE_HTML
