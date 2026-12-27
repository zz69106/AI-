"""S8：单聊入口放开后的行为。

覆盖点（与需求一一对应）：

1. 单聊消息不再回 ``GW-001``，进入正常解析流程；
2. 单聊能列出本人 pending 候选（群里被回「主体待定」后到私聊发任意内容）；
3. 回复序号 → 出票并兑换 → 提示「回群里继续」；
4. 序号不存在 → 明确报错，任务仍停在 ``NEED_ORG``；
5. 没有 pending 时按普通对话处理（闲聊 / 开票指令都行）；
6. 单聊按 ``user_id`` 隔离，不串到别人的单聊或别的群；群里仍然不列候选名单。
"""

from __future__ import annotations

from app.clock import iso
from tests.skeleton_support import (
    ORDER_TEXT,
    RecordingSink,
    clock,
    frame,
    make_app,
)

GOOD_TAX_1 = "91330100MA2ABCDE1R"
GOOD_TAX_2 = "91330100MA2ABCDE2W"
GOOD_TAX_3 = "91330100MA2ABCDE3E"
GOOD_TAX_4 = "91330100MA2ABCDE4T"


def _add_org(app, org_id: str, name: str, tax_no: str) -> str:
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


def _bind(app, *, chat_type: str, chat_id: str = "", user_id: str = "", org_ids=(), default=None):
    now = iso(app.clock.now())
    with app.db.transaction() as tx:
        for org_id in org_ids:
            app.bindings.add_org(
                tx,
                tenant_id=app.settings.tenant_id,
                chat_type=chat_type,
                chat_id=chat_id,
                user_id=user_id,
                org_id=org_id,
                is_default=(org_id == default),
                created_by="test",
                now=now,
            )


def _single(text: str, *, msgid: str, userid: str = "zhangsan") -> dict:
    raw = frame(text, msgid=msgid, chattype="single")
    raw["userid"] = userid
    raw["username"] = userid
    return raw


def _group(text: str, *, msgid: str, chat_id: str = "chat-1", userid: str = "zhangsan") -> dict:
    raw = frame(text, msgid=msgid)
    raw["chatid"] = chat_id
    raw["userid"] = userid
    raw["username"] = userid
    return raw


def _counts(app) -> dict[str, int]:
    with app.db.transaction() as tx:
        return {
            "tasks": tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"],
            "tickets": tx.execute("SELECT COUNT(*) AS c FROM org_select_ticket").fetchone()["c"],
            "redeemed": tx.execute(
                "SELECT COUNT(*) AS c FROM org_select_ticket WHERE state = 'redeemed'"
            ).fetchone()["c"],
        }


def _ledger(app, event_id: str) -> dict:
    with app.db.transaction() as tx:
        return app.ledger.by_event(tx, event_id)


# --- 1. 单聊进入解析：不再 GW-001 --------------------------------------------


def test_single_chat_message_enters_parsing_and_auto_binds(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司", GOOD_TAX_1)
        _bind(app, chat_type="single", user_id="zhangsan", org_ids=("org-a",))

        result = app.gateway.ingest(_single(ORDER_TEXT, msgid="single-auto"))

        assert result.accepted is True and result.task_id
        assert result.lane == "transaction"
        assert result.error_code is None
        task = app.pipeline.task(result.task_id)
        assert task["state"] == "PARSED"
        assert task["org_id"] == "org-a"
        with app.db.transaction() as tx:
            envelope = app.tasks.envelope_of(tx, result.task_id)
        # 单聊没有 chatid：空 chatid 不是异常，任务按 single 落库
        assert envelope["chat_type"] == "single"
        assert envelope["chat_id"] == ""
        assert envelope["initiator_user_id"] == "zhangsan"

        ledger = _ledger(app, "single-auto")
        assert ledger["decision"] == "accepted" and ledger["lane"] == "transaction"
        # 会话键用 user_id（不是空 chatid）
        assert ledger["idempotency_key"] == "ww-test-corp:zhangsan:single-auto"
        assert _counts(app) == {"tasks": 1, "tickets": 1, "redeemed": 1}
    finally:
        app.close()


def test_single_chat_multi_binding_lists_candidates_in_same_reply(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司", GOOD_TAX_1)
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind(app, chat_type="single", user_id="zhangsan", org_ids=("org-a", "org-b"))

        result = app.gateway.ingest(_single(ORDER_TEXT, msgid="single-multi"))

        assert result.accepted is True and result.task_id
        assert "主体待定" in result.reply.text
        # 单聊本身就是 1v1：同一条回复里直接给候选，不需要再发一条
        assert "1. 杭州甲公司" in result.reply.text
        assert "2. 杭州乙公司" in result.reply.text
        assert app.pipeline.task(result.task_id)["state"] == "NEED_ORG"
        assert _counts(app)["tickets"] == 0
    finally:
        app.close()


# --- 2. 单聊列出 pending 候选 ------------------------------------------------


def test_single_chat_lists_pending_candidates_from_group(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司", GOOD_TAX_1)
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind(app, chat_type="group", chat_id="chat-1", org_ids=("org-a", "org-b"))

        group_result = app.gateway.ingest(_group(ORDER_TEXT, msgid="group-pending"))
        assert group_result.accepted and group_result.task_id
        # 群里的回复仍然不列名单
        assert "杭州甲公司" not in group_result.reply.text
        assert "1. 杭州甲公司" not in group_result.reply.text

        listed = app.gateway.ingest(_single("选主体", msgid="single-list"))

        assert listed.accepted is True
        assert listed.task_id == group_result.task_id
        assert "1. 杭州甲公司" in listed.reply.text
        assert "2. 杭州乙公司" in listed.reply.text
        assert "请回复序号" in listed.reply.text
        # 列名单不建新任务、不出票
        assert _counts(app) == {"tasks": 1, "tickets": 0, "redeemed": 0}
        ledger = _ledger(app, "single-list")
        assert ledger["decision"] == "accepted" and ledger["lane"] == "transaction"
        assert ledger["task_id"] == group_result.task_id
    finally:
        app.close()


# --- 3. 选中序号 → 出票 + 兑换 -----------------------------------------------


def test_single_chat_choose_index_issues_and_redeems_ticket(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司", GOOD_TAX_1)
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind(app, chat_type="group", chat_id="chat-1", org_ids=("org-a", "org-b"))
        group_result = app.gateway.ingest(_group(ORDER_TEXT, msgid="group-choose"))

        chosen = app.gateway.ingest(_single("2", msgid="single-choose"))

        assert chosen.accepted is True
        assert chosen.task_id == group_result.task_id
        task = app.pipeline.task(chosen.task_id)
        assert task["state"] == "PARSED"
        assert task["org_id"] == "org-b"
        assert task["org_source"] == "private_chat"
        assert "已按序号 2 选择开票主体：杭州乙公司" in chosen.reply.text
        assert "已出票并兑换" in chosen.reply.text
        assert "回群里继续" in chosen.reply.text
        assert _counts(app) == {"tasks": 1, "tickets": 1, "redeemed": 1}
        assert _ledger(app, "single-choose")["decision"] == "accepted"
    finally:
        app.close()


# --- 4. 序号不存在 → 明确报错 -------------------------------------------------


def test_single_chat_choose_unknown_index_reports_error(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司", GOOD_TAX_1)
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _bind(app, chat_type="group", chat_id="chat-1", org_ids=("org-a", "org-b"))
        group_result = app.gateway.ingest(_group(ORDER_TEXT, msgid="group-bad-index"))

        bad = app.gateway.ingest(_single("9", msgid="single-bad-index"))

        assert bad.accepted is False
        assert bad.error_code == "CHAT_BIND_INDEX_INVALID"
        assert "选择失败" in bad.reply.text
        assert "1..2" in bad.reply.text
        # 任务仍停在 NEED_ORG，没有出票
        assert app.pipeline.task(group_result.task_id)["state"] == "NEED_ORG"
        assert _counts(app) == {"tasks": 1, "tickets": 0, "redeemed": 0}
        ledger = _ledger(app, "single-bad-index")
        assert ledger["decision"] == "rejected"
        assert ledger["decision_code"] == "CHAT_BIND_INDEX_INVALID"
    finally:
        app.close()


# --- 5. 没有 pending → 普通对话 -----------------------------------------------


def test_single_chat_without_pending_is_normal_chat(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司", GOOD_TAX_1)
        _bind(app, chat_type="single", user_id="zhangsan", org_ids=("org-a",))

        result = app.gateway.ingest(_single("你好，在吗？", msgid="single-chat-lane"))

        assert result.accepted is True
        assert result.lane == "chat"
        assert result.task_id is None
        assert _counts(app) == {"tasks": 0, "tickets": 0, "redeemed": 0}
        ledger = _ledger(app, "single-chat-lane")
        assert ledger["decision"] == "accepted" and ledger["lane"] == "chat"
        # 对话车道不落正文
        assert ledger["text"] is None
    finally:
        app.close()


# --- 6. 单聊 ↔ 群聊、单聊 ↔ 单聊 互不串 ---------------------------------------


def test_single_chat_isolation_between_users_and_groups(tmp_path):
    sink = RecordingSink()
    app = make_app(tmp_path, sink=sink)
    try:
        _add_org(app, "org-a", "杭州甲公司", GOOD_TAX_1)
        _add_org(app, "org-b", "杭州乙公司", GOOD_TAX_2)
        _add_org(app, "org-c", "宁波丙公司", GOOD_TAX_3)
        _add_org(app, "org-d", "宁波丁公司", GOOD_TAX_4)
        _bind(app, chat_type="group", chat_id="chat-1", org_ids=("org-a", "org-b"))
        _bind(app, chat_type="group", chat_id="chat-2", org_ids=("org-c", "org-d"))

        zhangsan_task = app.gateway.ingest(_group(ORDER_TEXT, msgid="iso-group-1"))
        lisi_task = app.gateway.ingest(
            _group(ORDER_TEXT, msgid="iso-group-2", chat_id="chat-2", userid="lisi")
        )
        assert zhangsan_task.task_id and lisi_task.task_id

        # lisi 的单聊只会看到自己的候选，看不到 zhangsan 的
        lisi_list = app.gateway.ingest(_single("选主体", msgid="iso-lisi-list", userid="lisi"))
        assert "宁波丙公司" in lisi_list.reply.text
        assert "杭州甲公司" not in lisi_list.reply.text
        assert lisi_list.task_id == lisi_task.task_id

        # 群里发「选主体」仍然不列名单（群里永不展示候选）
        group_ask = app.gateway.ingest(_group("选主体", msgid="iso-group-ask"))
        assert group_ask.lane == "chat"
        assert "杭州甲公司" not in group_ask.reply.text
        assert "请回复序号" not in group_ask.reply.text

        # lisi 选序号只动自己的任务
        lisi_choose = app.gateway.ingest(_single("1", msgid="iso-lisi-choose", userid="lisi"))
        assert lisi_choose.accepted is True
        assert app.pipeline.task(lisi_task.task_id)["state"] == "PARSED"
        assert app.pipeline.task(zhangsan_task.task_id)["state"] == "NEED_ORG"

        # zhangsan 之后仍能正常选自己的
        zhangsan_list = app.gateway.ingest(
            _single("选主体", msgid="iso-zhangsan-list", userid="zhangsan")
        )
        assert "杭州甲公司" in zhangsan_list.reply.text
        assert "宁波丙公司" not in zhangsan_list.reply.text
        assert zhangsan_list.task_id == zhangsan_task.task_id
    finally:
        app.close()
