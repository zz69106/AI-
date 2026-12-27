"""S3 存档：按年落盘、用 task_id 命名、state 单向、失败/冲突留痕。

存档一律用**合成 PDF**（`%PDF-1.4` 头 + 一行说明），不含任何真实发票数据。
"""

from __future__ import annotations

import hashlib
import sqlite3

import pytest

from app.clock import iso
from app.errors import AppError
from tests.skeleton_support import ORDER_TEXT, clock, frame, make_app, seed_org


def synthetic_pdf(tag: str) -> bytes:
    return (
        "%PDF-1.4\n"
        f"% 合成票样（无真实发票数据）tag={tag}\n"
        "1 0 obj<< /Type /Catalog >>endobj\n"
        "trailer<< /Root 1 0 R >>\n"
        "%%EOF\n"
    ).encode("utf-8")


def succeeded_task(app, org_id: str, *, msgid: str = "msg-s3", invoice_no: str = "SYNTH-0001"):
    result = app.gateway.ingest(frame(ORDER_TEXT, msgid=msgid))
    assert result.accepted and result.task_id
    task_id = result.task_id
    ticket = app.pipeline.issue_ticket(
        task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
    )
    app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
    app.pipeline.quote(task_id)
    app.pipeline.draft(task_id)
    app.pipeline.request_confirm(task_id)
    app.state_machine.advance(
        task_id,
        "SUBMITTING",
        event="confirm",
        by="zhangsan",
        patch={
            "confirmed_by": "zhangsan",
            "confirmed_at": iso(clock().now()),
            "remote_task_file": f"RTF-{invoice_no}",
            "remote_request_id": f"req-{invoice_no}",
        },
    )
    return app.state_machine.advance(
        task_id,
        "SUCCEEDED",
        event="submit_ok",
        by="system",
        patch={"invoice_no": invoice_no, "invoice_date": "2026-12-27"},
    )


def test_archive_writes_by_year_and_task_id(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)
        pdf = synthetic_pdf(task["task_id"])

        result = app.pipeline.archive_artifacts(task["task_id"], {"pdf": pdf}, by="ops")

        rel_path = f"2026/{task['task_id']}.pdf"
        stored = tmp_path / "archive" / "2026" / f"{task['task_id']}.pdf"
        digest = hashlib.sha256(pdf).hexdigest()

        assert result.archive_state == "ARCHIVED"
        assert stored.read_bytes() == pdf
        assert stored.name == f"{task['task_id']}.pdf"        # 文件名只用 task_id，无自增序号

        with app.db.transaction() as tx:
            row = app.tasks.load(tx, task["task_id"])
            objects = app.archive_repo.objects(tx, task["task_id"])
            audits = app.ledger.audit_trail(tx, task["task_id"])

        assert row["state"] == "SUCCEEDED"
        assert row["archive_state"] == "ARCHIVED"
        assert row["pdf_path"] == rel_path
        assert row["pdf_sha256"] == digest
        assert not row["pdf_path"].startswith(("/", "\\")) and ":" not in row["pdf_path"]
        assert [(o["kind"], o["rel_path"], o["archive_state"]) for o in objects] == [
            ("pdf", rel_path, "ARCHIVED")
        ]
        assert objects[0]["sha256"] == digest and objects[0]["bytes"] == len(pdf)
        assert audits[-1]["action"] == "archive.write" and audits[-1]["outcome"] == "ok"
    finally:
        app.close()


def test_archive_stores_ofd_and_xml_when_enabled(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)
        artifacts = {
            "pdf": synthetic_pdf(task["task_id"]),
            "ofd": b"OFD-SYNTHETIC",
            "xml": b"<invoice>Synthetic</invoice>",
        }

        result = app.pipeline.archive_artifacts(task["task_id"], artifacts, by="ops")

        assert result.archive_state == "ARCHIVED"
        with app.db.transaction() as tx:
            row = app.tasks.load(tx, task["task_id"])
            kinds = {o["kind"] for o in app.archive_repo.objects(tx, task["task_id"])}
        assert kinds == {"pdf", "ofd", "xml"}
        assert row["ofd_path"] == f"2026/{task['task_id']}.ofd"
        assert row["xml_path"] == f"2026/{task['task_id']}.xml"
    finally:
        app.close()


def test_archive_write_failure_marks_failed_and_cleans_files(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)

        def boom(path, data):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("app.archive.service.write_atomic", boom)

        with pytest.raises(AppError) as excinfo:
            app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("x")}, by="ops")
        assert excinfo.value.code == "ARCHIVE_WRITE_FAILED"

        with app.db.transaction() as tx:
            row = app.tasks.load(tx, task["task_id"])
            objects = app.archive_repo.objects(tx, task["task_id"])
            audits = app.ledger.audit_trail(tx, task["task_id"])

        assert row["archive_state"] == "ARCHIVE_FAILED"
        assert row.get("pdf_path") is None
        assert [(o["kind"], o["archive_state"], o["written_at"]) for o in objects] == [
            ("pdf", "ARCHIVE_FAILED", None)
        ]
        assert audits[-1]["action"] == "archive.write"
        assert audits[-1]["outcome"] == "error"
        assert audits[-1]["error_code"] == "ARCHIVE_WRITE_FAILED"
        assert not (tmp_path / "archive" / "2026" / f"{task['task_id']}.pdf").exists()
    finally:
        app.close()


def test_duplicate_archive_is_conflict_and_never_overwrites(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)
        target = tmp_path / "archive" / "2026" / f"{task['task_id']}.pdf"

        app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("first")}, by="ops")
        original = target.read_bytes()

        with pytest.raises(AppError) as excinfo:
            app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("second")}, by="ops")
        assert excinfo.value.code == "ARCHIVE_CONFLICT"

        with app.db.transaction() as tx:
            row = app.tasks.load(tx, task["task_id"])
            audits = app.ledger.audit_trail(tx, task["task_id"])

        assert row["archive_state"] == "CONFLICT"
        assert target.read_bytes() == original          # 已有产物不覆盖
        assert audits[-1]["action"] == "archive.conflict"
        assert audits[-1]["outcome"] == "denied"
        assert audits[-1]["error_code"] == "ARCHIVE_CONFLICT"

        # 再试一次仍是冲突：CONFLICT 是终态，不回退、不重复写
        with pytest.raises(AppError) as again:
            app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("third")}, by="ops")
        assert again.value.code == "ARCHIVE_CONFLICT"
        with app.db.transaction() as tx:
            assert app.tasks.load(tx, task["task_id"])["archive_state"] == "CONFLICT"
        assert target.read_bytes() == original
    finally:
        app.close()


def test_existing_target_without_record_is_conflict(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)
        target = tmp_path / "archive" / "2026" / f"{task['task_id']}.pdf"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"PRE-EXISTING")

        with pytest.raises(AppError) as excinfo:
            app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("x")}, by="ops")
        assert excinfo.value.code == "ARCHIVE_CONFLICT"

        with app.db.transaction() as tx:
            assert app.tasks.load(tx, task["task_id"])["archive_state"] == "CONFLICT"
        assert target.read_bytes() == b"PRE-EXISTING"
    finally:
        app.close()


def test_archive_requires_succeeded_task(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        result = app.gateway.ingest(frame(ORDER_TEXT, msgid="msg-s3-await"))
        task_id = result.task_id
        ticket = app.pipeline.issue_ticket(
            task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )
        app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")
        app.pipeline.quote(task_id)
        app.pipeline.draft(task_id)
        app.pipeline.request_confirm(task_id)

        with pytest.raises(AppError) as excinfo:
            app.pipeline.archive_artifacts(task_id, {"pdf": synthetic_pdf("x")}, by="ops")
        assert excinfo.value.code == "ARCHIVE_NOT_ALLOWED"

        with app.db.transaction() as tx:
            assert app.tasks.load(tx, task_id)["archive_state"] == "PENDING"
        assert not (tmp_path / "archive" / "2026" / f"{task_id}.pdf").exists()
    finally:
        app.close()


def test_archive_requires_pdf_and_rejects_unknown_kind(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)

        with pytest.raises(AppError) as excinfo:
            app.pipeline.archive_artifacts(task["task_id"], {"ofd": b"OFD"}, by="ops")
        assert excinfo.value.code == "ARCHIVE_PDF_REQUIRED"

        with pytest.raises(AppError) as excinfo:
            app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("x"), "jpg": b"x"}, by="ops")
        assert excinfo.value.code == "ARCHIVE_KIND_UNSUPPORTED"

        with app.db.transaction() as tx:
            assert app.tasks.load(tx, task["task_id"])["archive_state"] == "PENDING"
    finally:
        app.close()


def test_database_trigger_blocks_archive_state_rollback(tmp_path):
    app = make_app(tmp_path)
    try:
        org_id = seed_org(app)
        task = succeeded_task(app, org_id)
        app.pipeline.archive_artifacts(task["task_id"], {"pdf": synthetic_pdf("x")}, by="ops")

        with pytest.raises(sqlite3.IntegrityError) as excinfo:
            with app.db.transaction() as tx:
                tx.execute(
                    "UPDATE invoice_task SET archive_state = 'PENDING' WHERE task_id = ?",
                    (task["task_id"],),
                )
        assert "INV-ARCHIVE-STATE-ONEWAY" in str(excinfo.value)

        # 终态后只能升级为 CONFLICT（仍不许回到 PENDING）
        with app.db.transaction() as tx:
            tx.execute(
                "UPDATE invoice_task SET archive_state = 'CONFLICT' WHERE task_id = ?",
                (task["task_id"],),
            )
        with app.db.transaction() as tx:
            assert app.tasks.load(tx, task["task_id"])["archive_state"] == "CONFLICT"

        with pytest.raises(sqlite3.IntegrityError) as excinfo:
            with app.db.transaction() as tx:
                tx.execute(
                    "UPDATE invoice_task SET archive_state = 'ARCHIVED' WHERE task_id = ?",
                    (task["task_id"],),
                )
        assert "INV-ARCHIVE-STATE-ONEWAY" in str(excinfo.value)
    finally:
        app.close()
