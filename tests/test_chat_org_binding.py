"""群 / 单聊 → 开票主体匹配库（chat_org_binding）。

覆盖点：
- 交集 1 家 → 自动定主体（出 1 张 ticket 并立即兑换）；
- 交集 N 家 → 群里不列名单，发起人 1v1 序号选择，选中时才出票并兑换；
- 交集 0 家 → 无绑定 / 无权限 / 交集空分别拒绝，且不建任务、不全局兜底；
- scope=all → 取全部 active 主体，但仍要与用户授权求交集；
- 绑定停用 / 重新启用、跨群不串台、单聊多行 + 默认主体；
- 单聊绑定读写 + 默认主体（S8 起单聊入口已放开，按 user_id 解析）。
"""

from __future__ import annotations

import pytest

from app.cli import main
from app.clock import iso
from app.errors import AppError
from app.gateway.session import build_event
from app.orchestrator.slots import InvoiceExtraction
from tests.skeleton_support import (
    ORDER_TEXT,
    RecordingSink,
    clock,
    frame,
    make_app,
    write_config,
)

GOOD_TAX_1 = "91330100MA2ABCDE1R"
GOOD_TAX_2 = "91330100MA2ABCDE2W"


def _run(tmp_path, *argv):
    config_path, key_path = write_config(tmp_path)
    return main([*argv, "--config", str(config_path), "--key-file", str(key_path)])


def _add_org(app, org_id="org-a", name="杭州甲公司", tax_no=GOOD_TAX_1) -> str:
    with app.db.transaction() as tx:
        app.orgs.upsert(
            tx,
            tenant_id=app.settings.tenant_id,
            org_id=org_id,
            seller_name=name,
            seller_tax_no=tax_no,
            default_invoice_type="数电普票",
            now=iso(app.clock.now()),
        )
    return org_id


def _bind_group(app, chat_id="chat-1", org_ids=("org-a",), *, all_scope=False) -> None:
    now = iso(app.clock.now())
    with app.db.transaction() as tx:
        if all_scope:
            app.bindings.add_all(
                tx, tenant_id=app.settings.tenant_id, chat_id=chat_id, created_by="test", now=now
            )
            return
        for org_id in org_ids:
            app.bindings.add_org(
                tx,
                tenant_id=app.settings.tenant_id,
                chat_type="group",
                chat_id=chat_id,
                org_id=org_id,
                created_by="test",
                now=now,
            )


def _bind_single(app, user_id="zhangsan", org_ids=("org-a",), default=None) -> None:
    now = iso(app.clock.now())
    with app.db.transaction() as tx:
        for org_id in org_ids:
            app.bindings.add_org(
                tx,
                tenant_id=app.settings.tenant_id,
                chat_type="single",
                user_id=user_id,
                org_id=org_id,
                is_default=(org_id == default),
                created_by="test",
                now=now,
            )


def _extraction() -> InvoiceExtraction:
    return InvoiceExtraction(
        buyer_name="杭州测试贸易有限公司",
        buyer_tax_no="91330100MA2TEST01X",
        amount_with_tax=100000,
        invoice_type="数电普票",
        item_name="服务费",
        buyer_verified=True,
    )


def _event(user_id="zhangsan", chat_id="chat-1", msgid="bind-msg-1", chat_type="group"):
    event = build_event(
        frame(ORDER_TEXT, msgid=msgid, chattype=chat_type), now=iso(clock().now())
    )
    event["user_id"] = user_id
    event["chat_id"] = chat_id
    return event


def _counts(app) -> dict[str, int]:
    with app.db.transaction() as tx:
        return {
            "tasks": tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"],
            "tickets": tx.execute("SELECT COUNT(*) AS c FROM org_select_ticket").fetchone()["c"],
            "redeemed": tx.execute(
                "SELECT COUNT(*) AS c FROM org_select_ticket WHERE state = 'redeemed'"
            ).fetchone()["c"],
        }


# --- 1. 交集 1 家：自动定主体 ------------------------------------------------


def test_intersection_one_auto_binds_and_redeems_ticket(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a", "杭州甲公司")
        _bind_group(app, org_ids=("org-a",))

        resolution = app.pipeline.resolve_org(_event())
        assert resolution.is_auto
        assert [item.org_id for item in resolution.candidates] == ["org-a"]

        task = app.pipeline.begin(_event(msgid="bind-auto"), extraction=_extraction())

        assert task["state"] == "PARSED"
        assert task["org_id"] == "org-a"
        assert task["org_source"] == "private_chat"
        assert task["seller_name"] == "杭州甲公司"
        assert _counts(app) == {"tasks": 1, "tickets": 1, "redeemed": 1}
    finally:
        app.close()


# --- 2. 交集 N 家：群里不列名单，1v1 序号选择 ---------------------------------


def test_intersection_many_hides_names_in_group_and_chooses_by_index(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司")
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind_group(app, org_ids=("org-a", "org-b"))

        result = app.gateway.ingest(frame(ORDER_TEXT, msgid="bind-many"))
        assert result.accepted and result.task_id
        assert result.reply is not None
        # 群里那条回复不能出现任何候选名称，也不能出现序号名单
        assert "杭州甲公司" not in result.reply.text
        assert "杭州乙公司" not in result.reply.text
        assert "主体待定" in result.reply.text
        assert "1v1" in result.reply.text
        assert _counts(app)["tickets"] == 0

        task = app.pipeline.task(result.task_id)
        assert task["state"] == "NEED_ORG"
        assert len(task["org_pending"]["candidates"]) == 2

        prompt = app.pipeline.private_choices(task["task_id"], user_id="zhangsan")
        assert "1. 杭州甲公司" in prompt["prompt"]
        assert "2. 杭州乙公司" in prompt["prompt"]

        with pytest.raises(AppError) as exc:
            app.pipeline.private_choices(task["task_id"], user_id="lisi")
        assert exc.value.code == "CHAT_BIND_NOT_INITIATOR"

        chosen = app.pipeline.choose_org(task["task_id"], index=2, user_id="zhangsan")
        assert chosen["state"] == "PARSED"
        assert chosen["org_id"] == "org-b"
        assert _counts(app) == {"tasks": 1, "tickets": 1, "redeemed": 1}

        with pytest.raises(AppError) as exc2:
            app.pipeline.choose_org(task["task_id"], index=1, user_id="zhangsan")
        assert exc2.value.code == "CHAT_BIND_NO_PENDING_SELECTION"
    finally:
        app.close()


def test_choose_rejects_bad_index(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a", "杭州甲公司")
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind_group(app, org_ids=("org-a", "org-b"))
        task = app.pipeline.begin(_event(msgid="bind-index"), extraction=_extraction())

        for bad in (0, 3):
            with pytest.raises(AppError) as exc:
                app.pipeline.choose_org(task["task_id"], index=bad, user_id="zhangsan")
            assert exc.value.code == "CHAT_BIND_INDEX_INVALID"
    finally:
        app.close()


# --- 3. 交集 0 家：三种拒绝 ---------------------------------------------------


def test_no_binding_is_rejected_without_task(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a")
        result = app.gateway.ingest(frame(ORDER_TEXT, msgid="bind-none"))

        assert result.accepted is False
        assert result.error_code == "CHAT_BIND_NONE"
        assert _counts(app)["tasks"] == 0
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "bind-none")
        assert ledger["decision"] == "rejected"
        assert ledger["decision_code"] == "CHAT_BIND_NONE"
        assert sink.replies[-1].text == (
            "这个群还没有绑定开票主体。请群管理员打开本机看板，"
            "在「会话绑定」里给这个群勾选可用的开票主体。"
        )
    finally:
        app.close()


def test_user_without_grant_is_rejected_as_no_permission(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a")
        _bind_group(app, org_ids=("org-a",))
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            # 授权表一旦有记录即进入严格模式；这里只授权 lisi，zhangsan 没有任何授权
            app.orgs.grant_add(
                tx,
                tenant_id=app.settings.tenant_id,
                user_id="lisi",
                org_id="org-a",
                granted_by="ops",
                now=now,
            )

        resolution = app.pipeline.resolve_org(_event(user_id="zhangsan"))
        assert resolution.is_reject
        assert resolution.code == "CHAT_BIND_NO_PERMISSION"

        result = app.gateway.ingest(frame(ORDER_TEXT, msgid="bind-no-grant"))
        assert result.error_code == "CHAT_BIND_NO_PERMISSION"
        assert _counts(app)["tasks"] == 0
    finally:
        app.close()


def test_empty_intersection_is_rejected_distinctly(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a", "杭州甲公司")
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind_group(app, org_ids=("org-a",))
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            app.orgs.grant_add(
                tx,
                tenant_id=app.settings.tenant_id,
                user_id="zhangsan",
                org_id="org-b",
                granted_by="ops",
                now=now,
            )

        resolution = app.pipeline.resolve_org(_event())
        assert resolution.code == "CHAT_BIND_INTERSECTION_EMPTY"

        result = app.gateway.ingest(frame(ORDER_TEXT, msgid="bind-empty"))
        assert result.error_code == "CHAT_BIND_INTERSECTION_EMPTY"
        assert _counts(app)["tasks"] == 0
    finally:
        app.close()


# --- 4. scope=all ------------------------------------------------------------


def test_scope_all_covers_active_orgs_but_still_intersects_grants(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a", "杭州甲公司")
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind_group(app, all_scope=True)

        # 两家都可用 → N（仍需要 1v1 选择）
        resolution = app.pipeline.resolve_org(_event())
        assert resolution.is_choose
        assert [item.org_id for item in resolution.candidates] == ["org-a", "org-b"]

        # 只授权 org-a：all 不能绕过授权，交集仍只有 1 家 → 自动
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            app.orgs.grant_add(
                tx,
                tenant_id=app.settings.tenant_id,
                user_id="zhangsan",
                org_id="org-a",
                granted_by="ops",
                now=now,
            )
        resolution = app.pipeline.resolve_org(_event())
        assert resolution.is_auto
        assert resolution.candidates[0].org_id == "org-a"

        # 另一个人没有任何授权 → 无权限，而不是"全绑定就都能开"
        other = app.pipeline.resolve_org(_event(user_id="lisi", msgid="bind-all-lisi"))
        assert other.code == "CHAT_BIND_NO_PERMISSION"
    finally:
        app.close()


def test_scope_all_rejects_when_no_active_org(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a")
        _bind_group(app, all_scope=True)
        with app.db.transaction() as tx:
            app.orgs.disable(
                tx, tenant_id=app.settings.tenant_id, org_id="org-a", now=iso(app.clock.now())
            )
        resolution = app.pipeline.resolve_org(_event())
        assert resolution.code == "CHAT_BIND_NO_ACTIVE_ORG"
    finally:
        app.close()


# --- 5. 绑定停用 / 重新启用 ---------------------------------------------------


def test_disabled_binding_is_ignored_and_can_be_reactivated(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a")
        _bind_group(app, org_ids=("org-a",))
        now = iso(app.clock.now())
        with app.db.transaction() as tx:
            app.bindings.remove_org(
                tx,
                tenant_id=app.settings.tenant_id,
                chat_type="group",
                chat_id="chat-1",
                org_id="org-a",
                removed_by="ops",
                now=now,
            )
        assert app.pipeline.resolve_org(_event()).code == "CHAT_BIND_NONE"

        with app.db.transaction() as tx:
            app.bindings.add_org(
                tx,
                tenant_id=app.settings.tenant_id,
                chat_type="group",
                chat_id="chat-1",
                org_id="org-a",
                created_by="ops",
                now=now,
            )
        assert app.pipeline.resolve_org(_event()).is_auto
    finally:
        app.close()


def test_binding_to_disabled_org_reports_binding_inactive(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a")
        _bind_group(app, org_ids=("org-a",))
        with app.db.transaction() as tx:
            app.orgs.disable(
                tx, tenant_id=app.settings.tenant_id, org_id="org-a", now=iso(app.clock.now())
            )
        resolution = app.pipeline.resolve_org(_event())
        assert resolution.code == "CHAT_BIND_BINDING_INACTIVE"
    finally:
        app.close()


# --- 6. 跨群不串台 ------------------------------------------------------------


def test_same_user_gets_different_org_sets_in_different_groups(tmp_path):
    app = make_app(tmp_path)
    try:
        _add_org(app, "org-a", "杭州甲公司")
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind_group(app, "chat-1", ("org-a",))
        _bind_group(app, "chat-2", ("org-b",))

        first = app.pipeline.resolve_org(_event(chat_id="chat-1", msgid="bind-g1"))
        second = app.pipeline.resolve_org(_event(chat_id="chat-2", msgid="bind-g2"))
        assert first.is_auto and first.candidates[0].org_id == "org-a"
        assert second.is_auto and second.candidates[0].org_id == "org-b"

        task = app.pipeline.begin(
            _event(chat_id="chat-2", msgid="bind-g2-task"), extraction=_extraction()
        )
        assert task["org_id"] == "org-b"
    finally:
        app.close()


# --- 7. 单聊绑定读写 + 默认主体 -----------------------------------------------


def test_single_chat_binding_read_write_and_default(tmp_path):
    assert _run(tmp_path, "org-add", "--name", "杭州甲公司", "--tax-no", GOOD_TAX_1) == 0
    assert _run(tmp_path, "org-add", "--name", "杭州乙公司", "--tax-no", GOOD_TAX_2) == 0
    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "single",
            "--user-id",
            "zhangsan",
            "--org-id",
            "org-BCDE1R",
            "--org-id",
            "org-BCDE2W",
        )
        == 0
    )
    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "single",
            "--user-id",
            "zhangsan",
            "--org-id",
            "org-BCDE1R",
            "--default",
        )
        == 0
    )

    app = make_app(tmp_path)
    try:
        with app.db.transaction() as tx:
            rows = app.bindings.list(tx, app.settings.tenant_id, chat_type="single")
        assert len(rows) == 2
        assert [row["org_id"] for row in rows if row["is_default"] == 1] == ["org-BCDE1R"]

        resolution = app.pipeline.resolve_org(
            _event(user_id="zhangsan", chat_type="single", chat_id="")
        )
        assert resolution.is_auto
        assert resolution.candidates[0].org_id == "org-BCDE1R"

        # S8 起单聊入口放开：单聊按 user_id 绑定解析，默认主体自动定，建单并兑换
        result = app.gateway.ingest(frame(ORDER_TEXT, msgid="bind-single", chattype="single"))
        assert result.accepted is True and result.task_id
        task = app.pipeline.task(result.task_id)
        assert task["state"] == "PARSED"
        assert task["org_id"] == "org-BCDE1R"
    finally:
        app.close()


# --- 8. CLI / 绑定形态校验 ----------------------------------------------------


def test_cli_group_binding_add_list_remove(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州甲公司", "--tax-no", GOOD_TAX_1) == 0
    capsys.readouterr()

    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--org-id",
            "org-BCDE1R",
        )
        == 0
    )
    assert "已绑定" in capsys.readouterr().out

    assert _run(tmp_path, "bind-list", "--chat-type", "group") == 0
    listed = capsys.readouterr().out
    assert "chat-1" in listed and "org-BCDE1R" in listed and "杭州甲公司" in listed

    assert (
        _run(
            tmp_path,
            "bind-remove",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--org-id",
            "org-BCDE1R",
        )
        == 0
    )
    assert "已移除" in capsys.readouterr().out

    assert _run(tmp_path, "bind-list", "--chat-type", "group") == 0
    assert "没有匹配" in capsys.readouterr().out
    assert _run(tmp_path, "bind-list", "--chat-type", "group", "--include-disabled") == 0
    assert "disabled" in capsys.readouterr().out


def test_cli_scope_all_requires_internal_admin_confirmation(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州甲公司", "--tax-no", GOOD_TAX_1) == 0
    capsys.readouterr()

    assert (
        _run(tmp_path, "bind-add", "--chat-type", "group", "--chat-id", "chat-1", "--all") == 2
    )
    assert "CHAT_BIND_ALL_REQUIRES_ADMIN_CONFIRM" in capsys.readouterr().err

    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "single",
            "--user-id",
            "zhangsan",
            "--all",
            "--confirm-internal-admin-group",
        )
        == 2
    )
    assert "CHAT_BIND_ALL_ONLY_GROUP" in capsys.readouterr().err

    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--all",
            "--confirm-internal-admin-group",
        )
        == 0
    )
    assert "scope=all" in capsys.readouterr().out


def test_scope_all_and_org_binding_are_mutually_exclusive(tmp_path, capsys):
    assert _run(tmp_path, "org-add", "--name", "杭州甲公司", "--tax-no", GOOD_TAX_1) == 0
    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--org-id",
            "org-BCDE1R",
        )
        == 0
    )
    capsys.readouterr()

    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--all",
            "--confirm-internal-admin-group",
        )
        == 1
    )
    assert "CHAT_BIND_SCOPE_CONFLICT" in capsys.readouterr().err

    assert (
        _run(
            tmp_path,
            "bind-remove",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--org-id",
            "org-BCDE1R",
        )
        == 0
    )
    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--all",
            "--confirm-internal-admin-group",
        )
        == 0
    )
    capsys.readouterr()

    assert (
        _run(
            tmp_path,
            "bind-add",
            "--chat-type",
            "group",
            "--chat-id",
            "chat-1",
            "--org-id",
            "org-BCDE1R",
        )
        == 1
    )
    assert "CHAT_BIND_SCOPE_CONFLICT" in capsys.readouterr().err
