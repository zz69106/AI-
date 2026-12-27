"""看板动作白名单：四个动作生效，非白名单状态修改一律 404/405。"""

from __future__ import annotations

import base64

import pytest

from tests.console_support import (
    Client,
    need_org_task,
    start_console,
    succeeded_task,
    synthetic_pdf,
    unknown_task,
)
from tests.skeleton_support import make_app, seed_org


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def test_resend_pdf_enqueues_pending_notify(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    task = succeeded_task(app, org_id)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        status, _, payload = client.post("/api/actions/resend_pdf", {"task_id": task["task_id"]})
        assert status == 200
        assert payload["result"]["queued"] is True
        assert payload["result"]["payload_ref"] == task["pdf_path"]

        with app.db.transaction() as tx:
            rows = [dict(row) for row in tx.execute("SELECT * FROM pending_notify")]
            audits = [dict(row) for row in tx.execute("SELECT * FROM audit_event WHERE action = 'console.resend_pdf'")]
        assert len(rows) == 1
        assert rows[0]["state"] == "pending"
        assert rows[0]["payload_ref"] == task["pdf_path"]
        assert rows[0]["chat_id"] == "chat-1"
        assert audits and audits[0]["outcome"] == "ok"

        # 重复点按幂等：仍只有一条队列行，任务状态不变
        assert client.post("/api/actions/resend_pdf", {"task_id": task["task_id"]})[0] == 200
        with app.db.transaction() as tx:
            assert tx.execute("SELECT COUNT(*) AS n FROM pending_notify").fetchone()["n"] == 1
        assert app.pipeline.task(task["task_id"])["state"] == "SUCCEEDED"
    finally:
        server.stop()
        app.close()


def test_resend_pdf_requires_archived_succeeded_task(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    waiting = need_org_task(app, amount=901)
    no_archive = succeeded_task(
        app, org_id, msgid="msg-console-noarch", amount=1002, invoice_no="SYNTH-NOARCH", archive=False
    )
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        status, _, payload = client.post("/api/actions/resend_pdf", {"task_id": waiting["task_id"]})
        assert status == 409
        assert payload["error"]["code"] == "CONSOLE_RESEND_NOT_ALLOWED"

        status, _, payload = client.post("/api/actions/resend_pdf", {"task_id": no_archive["task_id"]})
        assert status == 409
        assert payload["error"]["code"] == "CONSOLE_RESEND_NO_PDF"

        with app.db.transaction() as tx:
            assert tx.execute("SELECT COUNT(*) AS n FROM pending_notify").fetchone()["n"] == 0
    finally:
        server.stop()
        app.close()


def test_regenerate_short_link_serves_archived_pdf(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    task = succeeded_task(app, org_id)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        status, _, payload = client.post(
            "/api/actions/regenerate_short_link", {"task_id": task["task_id"], "kind": "pdf"}
        )
        assert status == 200
        code = payload["result"]["code"]
        assert payload["result"]["path"] == f"/s/{code}"
        assert payload["result"]["url"].startswith("http://127.0.0.1:")

        # 短链是能力 URL：不带 cookie 也能取到本机存档文件
        status, headers, body = client.call(f"/s/{code}")
        assert status == 200
        assert headers.get("Content-Type") == "application/pdf"
        expected = (tmp_path / "archive" / "2026" / f"{task['task_id']}.pdf").read_bytes()
        assert body == expected

        # 重新生成：旧码立即失效
        status, _, payload = client.post(
            "/api/actions/regenerate_short_link", {"task_id": task["task_id"], "kind": "pdf"}
        )
        new_code = payload["result"]["code"]
        assert new_code != code
        assert client.call(f"/s/{code}")[0] == 404
        assert client.call(f"/s/{new_code}")[0] == 200

        assert client.call("/s/not-a-real-code")[0] == 404

        with app.db.transaction() as tx:
            rows = [dict(row) for row in tx.execute("SELECT * FROM console_short_link ORDER BY created_at, code")]
            revoked = [row for row in rows if row["revoked_at"]]
        assert len(rows) == 2 and len(revoked) == 1
    finally:
        server.stop()
        app.close()


def test_reconcile_unknown_needs_evidence_and_lands_terminal(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    task = unknown_task(app, org_id)
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        status, _, payload = client.post(
            "/api/actions/reconcile_unknown",
            {"task_id": task["task_id"], "conclusion": "SUCCEEDED", "evidence": "   "},
        )
        assert status == 400
        assert payload["error"]["code"] == "CONSOLE_EVIDENCE_REQUIRED"

        status, _, payload = client.post(
            "/api/actions/reconcile_unknown",
            {"task_id": task["task_id"], "conclusion": "PARSED", "evidence": "税局截图 #1"},
        )
        assert status == 400
        assert payload["error"]["code"] == "UNKNOWN_MANUAL_ONLY"

        status, _, payload = client.post(
            "/api/actions/reconcile_unknown",
            {
                "task_id": task["task_id"],
                "conclusion": "SUCCEEDED",
                "evidence": "电子税务局查询截图 #2026-12-27-01",
            },
        )
        assert status == 200
        assert payload["result"]["state"] == "SUCCEEDED"

        stored = app.pipeline.task(task["task_id"])
        assert stored["state"] == "SUCCEEDED"
        assert stored["terminal_at"]
        assert stored["reconcile"]["by"] == "console"
        assert stored["reconcile"]["conclusion"] == "SUCCEEDED"

        with app.db.transaction() as tx:
            audits = [
                dict(row)
                for row in tx.execute("SELECT * FROM audit_event WHERE action = 'console.reconcile_unknown'")
            ]
        assert len(audits) == 1 and audits[0]["outcome"] == "ok"

        # 已落定后再对账：拒绝
        status, _, payload = client.post(
            "/api/actions/reconcile_unknown",
            {"task_id": task["task_id"], "conclusion": "FAILED_FINAL", "evidence": "再来一次"},
        )
        assert status == 409
        assert payload["error"]["code"] == "CONSOLE_RECONCILE_NOT_UNKNOWN"
    finally:
        server.stop()
        app.close()


def test_backfill_archives_pdf_and_is_one_way(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    task = succeeded_task(
        app, org_id, msgid="msg-console-backfill", amount=1003, invoice_no="SYNTH-BF", archive=False
    )
    server = start_console(app)
    try:
        client = Client(server)
        client.login()
        pdf = synthetic_pdf("backfill")

        status, _, payload = client.post(
            "/api/actions/backfill",
            {"task_id": task["task_id"], "artifacts": {"pdf": _b64(pdf)}},
        )
        assert status == 200
        assert payload["result"]["archive_state"] == "ARCHIVED"

        stored = app.pipeline.task(task["task_id"])
        assert stored["archive_state"] == "ARCHIVED"
        assert (tmp_path / "archive" / "2026" / f"{task['task_id']}.pdf").read_bytes() == pdf

        with app.db.transaction() as tx:
            actions = {
                str(row["action"])
                for row in tx.execute("SELECT action FROM audit_event WHERE task_id = ?", (task["task_id"],))
            }
        assert {"console.backfill", "archive.write"} <= actions

        # 已归档后不再补录（单向状态，不覆盖产物）
        status, _, payload = client.post(
            "/api/actions/backfill",
            {"task_id": task["task_id"], "artifacts": {"pdf": _b64(synthetic_pdf("again"))}},
        )
        assert status == 409
        assert payload["error"]["code"] == "CONSOLE_BACKFILL_NOT_ALLOWED"
        assert (tmp_path / "archive" / "2026" / f"{task['task_id']}.pdf").read_bytes() == pdf
    finally:
        server.stop()
        app.close()


def test_backfill_validates_kind_and_payload(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    task = succeeded_task(
        app, org_id, msgid="msg-console-bf-bad", amount=1004, invoice_no="SYNTH-BF-BAD", archive=False
    )
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        status, _, payload = client.post(
            "/api/actions/backfill",
            {"task_id": task["task_id"], "artifacts": {"ofd": _b64(b"OFD")}},
        )
        assert status == 400
        assert payload["error"]["code"] == "ARCHIVE_PDF_REQUIRED"

        status, _, payload = client.post(
            "/api/actions/backfill",
            {"task_id": task["task_id"], "artifacts": {"pdf": "not-base64!!"}},
        )
        assert status == 400
        assert payload["error"]["code"] == "CONSOLE_BAD_REQUEST"

        status, _, payload = client.post(
            "/api/actions/backfill",
            {"task_id": task["task_id"], "artifacts": {"pdf": _b64(b""), "jpg": _b64(b"x")}},
        )
        assert status == 400
    finally:
        server.stop()
        app.close()


def test_non_whitelisted_state_writes_are_refused(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    task = succeeded_task(app, org_id)
    task_id = task["task_id"]
    server = start_console(app)
    try:
        client = Client(server)
        client.login()

        # 不存在的路由 → 404
        status, _, payload = client.post(f"/api/tasks/{task_id}/state", {"state": "FAILED_FINAL"})
        assert status == 404
        assert payload["error"]["code"] == "CONSOLE_NOT_FOUND"

        status, _, _ = client.post("/api/actions/state", {"task_id": task_id, "state": "FAILED_FINAL"})
        assert status == 404

        status, _, _ = client.post("/api/actions/set_state", {"task_id": task_id, "state": "SUCCEEDED"})
        assert status == 404

        # 已知路径用错方法 → 405
        status, headers, payload = client.post(f"/api/tasks/{task_id}", {"state": "FAILED_FINAL"})
        assert status == 405
        assert payload["error"]["code"] == "METHOD_NOT_ALLOWED"
        assert headers.get("Allow") == "GET"

        status, _, _ = client.json(f"/api/tasks/{task_id}", method="PUT", body={"state": "FAILED_FINAL"})
        assert status == 405

        status, _, _ = client.post("/api/board", {})
        assert status == 405

        status, headers, _ = client.call("/api/actions/resend_pdf", method="GET")
        assert status == 405
        assert headers.get("Allow") == "POST"

        status, _, _ = client.json(
            "/api/actions/reconcile_unknown", method="PATCH", body={"task_id": task_id}
        )
        assert status == 405

        # 白名单动作里夹带 state 字段也不会改状态
        status, _, _ = client.post(
            "/api/actions/resend_pdf", {"task_id": task_id, "state": "FAILED_FINAL"}
        )
        assert status == 200
        assert app.pipeline.task(task_id)["state"] == "SUCCEEDED"
    finally:
        server.stop()
        app.close()


def test_action_requires_session(tmp_path):
    app = make_app(tmp_path)
    org_id = seed_org(app)
    task = succeeded_task(app, org_id)
    server = start_console(app)
    try:
        client = Client(server)
        status, _, payload = client.post(
            "/api/actions/regenerate_short_link", {"task_id": task["task_id"]}
        )
        assert status == 401
        assert payload["error"]["code"] == "CONSOLE_UNAUTHORIZED"
        with app.db.transaction() as tx:
            assert tx.execute("SELECT COUNT(*) AS n FROM console_short_link").fetchone()["n"] == 0
    finally:
        server.stop()
        app.close()
