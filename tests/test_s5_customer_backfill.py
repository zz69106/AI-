"""S5：模型没查客户就直接给名称/税号时，代码补调一次 ``search_customer``。

真机问题（lane=transaction, task_id=None, code=MODEL_FACT_UNVERIFIED）：
模型有查客户工具却不先查，直接输出 ``buyer_name``，被防编造闸门一律当成编造拦下。

这里全部用真机返回样本（``tests/fixtures/lemon/``）驱动真 ``LemonInvoiceTools``，
只把子进程换成按 query 查表的桩，不连任何真实服务。
"""

from __future__ import annotations

import json
import subprocess
from decimal import Decimal
from pathlib import Path

from app.adapters.invoice_tools_lemon import LemonInvoiceTools
from app.adapters.lemon_cli import LemonCli, LemonCliConfig
from tests.model_support import ScriptedModel, final_json, response, tool_call
from tests.skeleton_support import frame, make_app, seed_org

FIXTURES = Path(__file__).parent / "fixtures" / "lemon"

# 真机样本里的客户（昌邑德勤企业管理有限公司 / 税号 9137078606590107X6）
REAL_NAME = "昌邑德勤企业管理有限公司"
REAL_TAX_NO = "9137078606590107X6"
# 模型这一轮"查了但没查到客户"的查询（模拟它没去查名字却给了名字）
NOISE_QUERY = "服务费"

AMOUNT_SLOTS = {"amount_yuan": "1000", "invoice_type": "数电普票", "item_name": "服务费"}


class Proc:
    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = "") -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


class Provider:
    def get(self, ref: str) -> str:
        return "sk-lemon-test"


def real_payload(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_tools(tmp_path, by_query):
    """``by_query``：query → 样本文件名或异常实例；返回 (tools, 实际查询过的 query 列表)。"""
    launcher = tmp_path / "skill-launcher.exe"
    launcher.write_text("bin", encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    config = LemonCliConfig(
        launcher_path=str(launcher),
        runtime_dir=str(runtime),
        workspace_dir=str(tmp_path / "ws"),
        cache_dir=str(tmp_path / "cache"),
        api_key_ref="lemon.api_key",
        throttle_seconds=0.0,
        cache_ttl_seconds=300,
        timeout_seconds=5,
    )
    queries: list[str] = []

    def spawn(cmd, **kwargs):
        argv = [str(item) for item in cmd]
        query = argv[argv.index("--query") + 1]
        queries.append(query)
        item = by_query.get(query)
        if item is None:
            raise AssertionError(f"未准备的查询：{query}")
        if isinstance(item, Exception):
            raise item
        return Proc(stdout=real_payload(item))

    cli = LemonCli(config, provider=Provider(), spawn=spawn)
    return LemonInvoiceTools(cli=cli, tax_rate=Decimal("0.06")), queries


def _task(app, task_id):
    with app.db.transaction() as tx:
        return app.tasks.load(tx, task_id)


def _counts(app) -> tuple[int, int]:
    with app.db.transaction() as tx:
        tasks = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
        locks = tx.execute("SELECT COUNT(*) AS c FROM dedup_lock").fetchone()["c"]
    return tasks, locks


def _app(tmp_path, model, tools):
    return make_app(tmp_path, model=model, tools=tools)


# ---------------------------------------------------------------------------
# 1. 没查客户但名字真实：补查命中唯一客户 → 视为合法
# ---------------------------------------------------------------------------


def test_backfill_hits_real_unique_customer_and_creates_task(tmp_path):
    tools, queries = fixture_tools(
        tmp_path,
        {
            NOISE_QUERY: "search_enterprise_empty.json",
            REAL_NAME: "search_enterprise_unique.json",
        },
    )
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": NOISE_QUERY}),)),
            final_json(action="create_invoice", buyer_name=REAL_NAME, **AMOUNT_SLOTS),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        seed_org(app)
        result = app.gateway.ingest(
            frame(f"给{REAL_NAME}开一张 1000 元的数电普票，服务费", msgid="s5-backfill-hit")
        )

        assert result.accepted is True, result
        assert result.task_id
        task = _task(app, result.task_id)
        assert task["state"] == "NEED_ORG"
        assert task["buyer_name"] == REAL_NAME
        assert task["buyer_tax_no"] == REAL_TAX_NO
        assert task["buyer_source"] == "history"
        assert task["amount_with_tax"] == 100000
        assert task["tax_total"] == 5660
        assert "主体待定" in result.reply.text

        # 补查只发生一次：模型那次 + 代码补查一次，没有循环
        assert queries == [NOISE_QUERY, REAL_NAME]
        assert [item["tool"] for item in task["tool_calls"]] == ["search_customer", "search_customer"]
        assert task["tool_calls"][1]["origin"] == "auto_backfill"
        assert "origin" not in task["tool_calls"][0]
    finally:
        app.close()


def test_customer_id_placeholder_is_restored_before_fact_lookup(tmp_path):
    """真机回归：模型把 customer_id 填成 [[TAXNO_1]]，facts 的键却是真实税号。

    模型只能看到脱敏后的文本，因此会把占位符当 id 回填；facts 来自工具返回的真实值。
    不还原 customer_id 就取不到事实，正常客户会被误判成 MODEL_FACT_UNVERIFIED。
    """
    tools, queries = fixture_tools(tmp_path, {REAL_TAX_NO: "search_enterprise_unique.json"})
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": "[[TAXNO_1]]"}),)),
            final_json(action="create_invoice", customer_id="[[TAXNO_1]]", **AMOUNT_SLOTS),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        seed_org(app)
        result = app.gateway.ingest(
            frame(f"给{REAL_TAX_NO}开一张 1000 元的数电普票", msgid="s5-customer-id-placeholder")
        )

        assert result.accepted is True, result
        task = _task(app, result.task_id)
        assert task["state"] == "NEED_ORG"
        assert task["buyer_name"] == REAL_NAME
        assert task["buyer_tax_no"] == REAL_TAX_NO
        assert task["amount_with_tax"] == 100000
        # 工具参数也还原过：模型传占位符，到工具层是真实税号
        assert queries == [REAL_TAX_NO]
    finally:
        app.close()


# ---------------------------------------------------------------------------
# 2. 没查客户且名字不存在：补查零命中 → 明确说"未查询到该企业信息"
# ---------------------------------------------------------------------------


def test_backfill_by_tax_no_only_hits_unique_customer(tmp_path):
    """只给税号也要补查：按税号命中唯一客户后即可继续。"""
    tools, queries = fixture_tools(
        tmp_path,
        {
            NOISE_QUERY: "search_enterprise_empty.json",
            REAL_TAX_NO: "search_enterprise_unique.json",
        },
    )
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": NOISE_QUERY}),)),
            final_json(action="create_invoice", buyer_tax_no=REAL_TAX_NO, **AMOUNT_SLOTS),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        seed_org(app)
        result = app.gateway.ingest(frame("开一张 1000 元的数电普票", msgid="s5-backfill-tax"))

        task = _task(app, result.task_id)
        assert task["state"] == "NEED_ORG"
        assert task["buyer_name"] == REAL_NAME
        assert task["buyer_tax_no"] == REAL_TAX_NO
        assert queries == [NOISE_QUERY, REAL_TAX_NO]
    finally:
        app.close()


def test_backfill_zero_hit_says_not_found_instead_of_fabrication(tmp_path):
    tools, queries = fixture_tools(
        tmp_path,
        {
            NOISE_QUERY: "search_enterprise_empty.json",
            "不存在科技有限公司": "search_enterprise_empty.json",
        },
    )
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": NOISE_QUERY}),)),
            final_json(action="create_invoice", buyer_name="不存在科技有限公司", **AMOUNT_SLOTS),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        result = app.gateway.ingest(
            frame("给不存在科技有限公司开一张 1000 元的数电普票", msgid="s5-backfill-miss")
        )

        assert result.accepted is False
        assert result.error_code == "MODEL_FACT_UNVERIFIED"
        assert result.task_id is None
        assert "未查询到该企业信息" in result.reply.text
        assert "不存在科技有限公司" in result.reply.text
        assert _counts(app) == (0, 0)
        assert queries == [NOISE_QUERY, "不存在科技有限公司"]
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "s5-backfill-miss")
        assert ledger["decision"] == "rejected"
        assert ledger["decision_code"] == "MODEL_FACT_UNVERIFIED"
    finally:
        app.close()


# ---------------------------------------------------------------------------
# 3. 补查命中多个候选：进入 NEED_CLARIFY，把候选列给用户选
# ---------------------------------------------------------------------------


def test_backfill_many_candidates_goes_need_clarify_with_candidates(tmp_path):
    tools, queries = fixture_tools(
        tmp_path,
        {
            NOISE_QUERY: "search_enterprise_empty.json",
            "德勤": "search_enterprise_many.json",
        },
    )
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": NOISE_QUERY}),)),
            final_json(action="create_invoice", buyer_name="德勤", **AMOUNT_SLOTS),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        result = app.gateway.ingest(frame("给德勤开一张 1000 元的数电普票", msgid="s5-backfill-many"))

        assert result.accepted is True
        assert result.task_id
        task = _task(app, result.task_id)
        assert task["state"] == "NEED_CLARIFY"
        assert task["buyer_name"] == "" and task["buyer_tax_no"] == ""
        assert task["amount_with_tax"] == 100000

        text = result.reply.text
        assert "多个匹配客户" in text
        assert "1. 德勤有限公司" in text
        assert "2. 意德勤有限公司" in text
        assert "另有 17 个未列出" in text   # candidate_count=19，只列真实返回的两条
        assert "1000 元" not in text, "金额已给出，不应重复追问金额"
        assert _counts(app)[1] == 0
        assert queries == [NOISE_QUERY, "德勤"]
    finally:
        app.close()


def test_backfill_many_candidates_also_asks_amount_when_missing(tmp_path):
    tools, _ = fixture_tools(
        tmp_path,
        {
            NOISE_QUERY: "search_enterprise_empty.json",
            "德勤": "search_enterprise_many.json",
        },
    )
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": NOISE_QUERY}),)),
            final_json(action="create_invoice", buyer_name="德勤", invoice_type="数电普票"),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        result = app.gateway.ingest(frame("给德勤开一张数电普票", msgid="s5-backfill-many-amount"))

        task = _task(app, result.task_id)
        assert task["state"] == "NEED_CLARIFY"
        assert task["amount_with_tax"] == 0
        assert "多个匹配客户" in result.reply.text
        assert "金额：请提供含税总金额" in result.reply.text
    finally:
        app.close()


# ---------------------------------------------------------------------------
# 4. 补查本身失败（LM-xxxx）：原样转述错误文本，不建任务
# ---------------------------------------------------------------------------


def test_backfill_failure_is_relayed_verbatim_without_task(tmp_path):
    tools, queries = fixture_tools(
        tmp_path,
        {
            NOISE_QUERY: "search_enterprise_empty.json",
            REAL_NAME: subprocess.TimeoutExpired(cmd="launcher", timeout=5),
        },
    )
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": NOISE_QUERY}),)),
            final_json(action="create_invoice", buyer_name=REAL_NAME, **AMOUNT_SLOTS),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        result = app.gateway.ingest(
            frame(f"给{REAL_NAME}开一张 1000 元的数电普票", msgid="s5-backfill-fail")
        )

        assert result.accepted is False
        assert result.error_code == "MODEL_TOOL_FAILED"
        assert result.task_id is None
        assert "柠檬云 CLI 调用超时" in result.reply.text
        assert "LM-4001" in result.reply.text
        assert "编造" not in result.reply.text
        assert _counts(app) == (0, 0)
        assert queries == [NOISE_QUERY, REAL_NAME], "超时不自动重试，补查也只发生一次"
    finally:
        app.close()


# ---------------------------------------------------------------------------
# 5. 原有真编造仍被拦：补查后与工具返回冲突、或工具事实已存在时凭空改口
# ---------------------------------------------------------------------------


def test_conflicting_tax_no_is_still_blocked_after_backfill(tmp_path):
    tools, queries = fixture_tools(
        tmp_path,
        {
            NOISE_QUERY: "search_enterprise_empty.json",
            REAL_NAME: "search_enterprise_unique.json",
        },
    )
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": NOISE_QUERY}),)),
            final_json(
                action="create_invoice",
                buyer_name=REAL_NAME,
                buyer_tax_no="91330100MA2FAKE01X",
                **AMOUNT_SLOTS,
            ),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        result = app.gateway.ingest(
            frame(f"给{REAL_NAME}开一张 1000 元的数电普票", msgid="s5-backfill-conflict")
        )

        assert result.accepted is False
        assert result.error_code == "MODEL_FACT_UNVERIFIED"
        assert "未通过工具核验" in result.reply.text
        assert "未查询到该企业信息" not in result.reply.text
        assert _counts(app) == (0, 0)
        assert queries == [NOISE_QUERY, REAL_NAME]
    finally:
        app.close()


def test_fabricated_name_is_blocked_without_second_backfill(tmp_path):
    """工具事实已经拿到（补查条件不成立），模型改口另一个名字 → 直接拦下，不再补查。"""
    tools, queries = fixture_tools(tmp_path, {REAL_NAME: "search_enterprise_unique.json"})
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": REAL_NAME}),)),
            final_json(action="create_invoice", buyer_name="不存在科技有限公司", **AMOUNT_SLOTS),
        ]
    )
    app = _app(tmp_path, model, tools)
    try:
        result = app.gateway.ingest(
            frame(f"给{REAL_NAME}开一张 1000 元的数电普票", msgid="s5-fabricated")
        )

        assert result.accepted is False
        assert result.error_code == "MODEL_FACT_UNVERIFIED"
        assert "未通过工具核验" in result.reply.text
        assert queries == [REAL_NAME], "facts 非空时不应再补查"
        assert _counts(app) == (0, 0)
    finally:
        app.close()
