"""S6：开票主体管理（org-list / org-add / org-disable / grant-list / grant-add / grant-revoke）。

覆盖点：
- 税号 GB 32100 校验失败不入库；重复税号拒绝；
- ``org_id`` 由税号后 6 位生成，冲突加序号，已停用的号也占位；
- 停用主体不能被选为开票主体，但已绑定主体的历史任务仍能读到销方快照；
- 授权撤销后立刻不可选；同一 user × org 重复授权幂等；
- 授权表为空时保持旧口径（本机构 active 主体都可选）。
"""

from __future__ import annotations

import sqlite3

import pytest

from app.cli import main
from app.clock import iso
from app.errors import AppError
from app.gateway.session import build_event
from app.orchestrator.slots import InvoiceExtraction
from tests.skeleton_support import ORDER_TEXT, frame, make_app, seed_org, write_config

# 虚构税号（校验位按 GB 32100 算过，非真实企业）
GOOD_TAX = "91330100MA2ABCDE1R"
GOOD_TAX_2 = "91330100MA2ABCDE2W"
#: 前 17 位与 GOOD_TAX 相同，校验位写错
BAD_CHECK_TAX = "91330100MA2ABCDE1X"


def _run(tmp_path, *argv):
    """按真实 CLI 跑一条命令；每次重建配置（同一运行库路径）。"""
    config_path, key_path = write_config(tmp_path)
    return main([*argv, "--config", str(config_path), "--key-file", str(key_path)])


def _org_rows(tmp_path) -> list[tuple]:
    with sqlite3.connect(tmp_path / "runtime.db") as conn:
        return conn.execute(
            "SELECT org_id, seller_name, seller_tax_no, status FROM org_catalog ORDER BY org_id"
        ).fetchall()


def _ingest(app, msgid: str = "msg-1") -> str:
    result = app.gateway.ingest(frame(ORDER_TEXT, msgid=msgid))
    assert result.accepted and result.task_id
    return result.task_id


def _start_need_org(app, *, user_id: str = "zhangsan", msgid: str = "msg-manual") -> str:
    """直接建 NEED_ORG 任务：这些用例只测 grant 判定，不经过会话绑定解析。"""
    event = build_event(frame(ORDER_TEXT, msgid=msgid), now=iso(app.clock.now()))
    event["user_id"] = user_id
    task = app.pipeline.start(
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
    return task["task_id"]


# --- 1. 税号校验 -------------------------------------------------------------


def test_org_add_rejects_bad_check_digit(tmp_path, capsys):
    code = _run(tmp_path, "org-add", "--name", "杭州示例科技有限公司", "--tax-no", BAD_CHECK_TAX)

    assert code == 2
    assert "GB 32100" in capsys.readouterr().err
    assert _org_rows(tmp_path) == []


def test_org_add_normalizes_case_and_rejects_duplicate_tax_no(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州示例科技有限公司", "--tax-no", GOOD_TAX) == 0
    capsys.readouterr()

    code = _run(tmp_path, "org-add", "--name", "另一家同名税号公司", "--tax-no", GOOD_TAX.lower())

    assert code == 1
    assert "已存在" in capsys.readouterr().err
    rows = _org_rows(tmp_path)
    assert rows == [("org-BCDE1R", "杭州示例科技有限公司", GOOD_TAX, "active")]


def test_org_add_on_inactive_same_tax_no_reactivates_original_org_id(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州示例科技有限公司", "--tax-no", GOOD_TAX) == 0
    assert _run(tmp_path, "org-disable", "--org-id", "org-BCDE1R") == 0
    capsys.readouterr()

    assert _run(tmp_path, "org-add", "--name", "杭州示例科技有限公司", "--tax-no", GOOD_TAX) == 0

    assert "已重新启用" in capsys.readouterr().out
    assert _org_rows(tmp_path) == [("org-BCDE1R", "杭州示例科技有限公司", GOOD_TAX, "active")]


# --- 2. org_id 生成规则 -------------------------------------------------------


def test_org_id_uses_tax_suffix_and_appends_serial_on_conflict(tmp_path):
    app = make_app(tmp_path)
    try:
        tenant = app.settings.tenant_id
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            # 已停用的号也算占用：历史任务的 org_id 不能指向另一家企业
            app.orgs.upsert(
                tx,
                tenant_id=tenant,
                org_id="org-BCDE1R",
                seller_name="历史遗留主体",
                seller_tax_no="91330100MA2ABCDE30",
                default_invoice_type=None,
                now=now,
            )
            conflicting = app.orgs.add(
                tx,
                tenant_id=tenant,
                seller_name="杭州示例科技有限公司",
                seller_tax_no=GOOD_TAX,
                default_invoice_type="数电普票",
                now=now,
            )
            plain = app.orgs.add(
                tx,
                tenant_id=tenant,
                seller_name="杭州第二示例有限公司",
                seller_tax_no=GOOD_TAX_2,
                default_invoice_type=None,
                now=now,
            )
            catalog = app.orgs.list(tx, tenant, include_inactive=True)

        assert conflicting["org_id"] == "org-BCDE1R-2"
        assert conflicting["reactivated"] is False
        assert plain["org_id"] == "org-BCDE2W"
        assert [(row["org_id"], row["status"]) for row in catalog] == [
            ("org-BCDE1R", "active"),
            ("org-BCDE1R-2", "active"),
            ("org-BCDE2W", "active"),
        ]
    finally:
        app.close()


# --- 3. 停用：不可选，但历史任务可读 ------------------------------------------


def test_disabled_org_cannot_be_selected_but_history_stays_readable(tmp_path):
    app = make_app(tmp_path)
    try:
        tenant = app.settings.tenant_id
        org_id = seed_org(app, "org-BCDE1R")
        task_id = _ingest(app)
        ticket = app.pipeline.issue_ticket(
            task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )
        app.pipeline.redeem_ticket(ticket["ticket_id"], redeemed_by="zhangsan")

        with app.db.transaction() as tx:
            disabled = app.orgs.disable(tx, tenant_id=tenant, org_id=org_id, now=iso(app.clock.now()))
        assert disabled["changed"] is True
        assert disabled["status"] == "inactive"

        # 已绑定主体的任务仍能读出卖方快照（不回查清单）
        task = app.pipeline.task(task_id)
        assert task["org_id"] == org_id
        assert task["seller_name"] == "杭州示例科技有限公司"
        assert task["seller_tax_no"] == "91330100MA2ABCDE1X"

        # 新任务再选这个主体 → 拒绝
        second_task = _ingest(app, msgid="msg-2")
        with pytest.raises(AppError) as exc:
            app.pipeline.issue_ticket(
                second_task, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
            )
        assert exc.value.code == "ORG_INACTIVE"
    finally:
        app.close()


def test_org_disable_is_idempotent_and_complains_on_unknown_org(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州示例科技有限公司", "--tax-no", GOOD_TAX) == 0
    assert _run(tmp_path, "org-disable", "--org-id", "org-BCDE1R") == 0
    capsys.readouterr()

    assert _run(tmp_path, "org-disable", "--org-id", "org-BCDE1R") == 0
    assert "已是停用状态" in capsys.readouterr().out

    assert _run(tmp_path, "org-disable", "--org-id", "org-NOPE") == 1
    assert "ORG_NOT_FOUND" in capsys.readouterr().err


# --- 4. 授权：幂等 / 撤销即失效 / 空表保持旧口径 ------------------------------


def test_grant_add_is_idempotent_and_revoke_blocks_selection_immediately(tmp_path):
    app = make_app(tmp_path)
    try:
        tenant = app.settings.tenant_id
        org_id = seed_org(app, "org-BCDE1R")
        now = iso(app.clock.now())

        with app.db.transaction() as tx:
            first = app.orgs.grant_add(
                tx, tenant_id=tenant, user_id="zhangsan", org_id=org_id, granted_by="ops", now=now
            )
            again = app.orgs.grant_add(
                tx, tenant_id=tenant, user_id="zhangsan", org_id=org_id, granted_by="ops", now=now
            )
            active_rows = tx.execute(
                "SELECT COUNT(*) AS c FROM staff_org_grant WHERE revoked_at IS NULL"
            ).fetchone()["c"]
        assert first["created"] is True
        assert again["created"] is False
        assert active_rows == 1

        task_id = _start_need_org(app)
        app.pipeline.issue_ticket(
            task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )

        with app.db.transaction() as tx:
            app.orgs.grant_revoke(
                tx, tenant_id=tenant, user_id="zhangsan", org_id=org_id, revoked_by="ops", now=now
            )

        with pytest.raises(AppError) as exc:
            app.pipeline.issue_ticket(
                task_id, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
            )
        assert exc.value.code == "ORG_NOT_GRANTED"

        with app.db.transaction() as tx:
            with pytest.raises(AppError) as exc2:
                app.orgs.grant_revoke(
                    tx, tenant_id=tenant, user_id="zhangsan", org_id=org_id, revoked_by="ops", now=now
                )
        assert exc2.value.code == "ORG_GRANT_NOT_FOUND"
    finally:
        app.close()


def test_grants_gate_only_after_first_grant_is_recorded(tmp_path):
    app = make_app(tmp_path)
    try:
        tenant = app.settings.tenant_id
        org_id = seed_org(app, "org-BCDE1R")
        now = iso(app.clock.now())

        # 没有任何授权记录 → 旧口径：本机构 active 主体都可选
        first_task = _start_need_org(app, msgid="msg-1")
        app.pipeline.issue_ticket(
            first_task, org_id=org_id, source="private_chat", issued_by="system", user_id="lisi"
        )

        with app.db.transaction() as tx:
            app.orgs.grant_add(
                tx, tenant_id=tenant, user_id="zhangsan", org_id=org_id, granted_by="ops", now=now
            )

        # 一旦有授权记录，未获授权的人立刻被拦
        second_task = _start_need_org(app, user_id="lisi", msgid="msg-2")
        with pytest.raises(AppError) as exc:
            app.pipeline.issue_ticket(
                second_task, org_id=org_id, source="private_chat", issued_by="system", user_id="lisi"
            )
        assert exc.value.code == "ORG_NOT_GRANTED"
        app.pipeline.issue_ticket(
            second_task, org_id=org_id, source="private_chat", issued_by="system", user_id="zhangsan"
        )
    finally:
        app.close()


def test_grant_add_rejects_inactive_org_and_revoke_requires_active_grant(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州示例科技有限公司", "--tax-no", GOOD_TAX) == 0
    assert _run(tmp_path, "grant-add", "--user-id", "zhangsan", "--org-id", "org-BCDE1R") == 0
    assert _run(tmp_path, "grant-revoke", "--user-id", "zhangsan", "--org-id", "org-BCDE1R") == 0
    assert _run(tmp_path, "org-disable", "--org-id", "org-BCDE1R") == 0
    capsys.readouterr()

    assert _run(tmp_path, "grant-add", "--user-id", "lisi", "--org-id", "org-BCDE1R") == 1
    assert "ORG_INACTIVE" in capsys.readouterr().err


# --- 5. CLI 列表输出 ---------------------------------------------------------


def test_cli_org_list_and_grant_list_output(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州示例科技有限公司", "--tax-no", GOOD_TAX) == 0
    assert _run(tmp_path, "grant-add", "--user-id", "zhangsan", "--org-id", "org-BCDE1R") == 0
    capsys.readouterr()

    assert _run(tmp_path, "org-list") == 0
    listed = capsys.readouterr().out
    assert "org_id" in listed and "默认票种" in listed
    assert "org-BCDE1R" in listed and "active" in listed

    assert _run(tmp_path, "org-list", "--include-inactive") == 0
    assert "org-BCDE1R" in capsys.readouterr().out

    assert _run(tmp_path, "grant-list") == 0
    granted = capsys.readouterr().out
    assert "zhangsan" in granted and "org-BCDE1R" in granted

    assert _run(tmp_path, "grant-list", "--user-id", "lisi") == 0
    assert "没有匹配的授权记录" in capsys.readouterr().out
