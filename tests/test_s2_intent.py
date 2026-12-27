"""S2：模型车道判定、槽位抽取、澄清与防编造。"""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest

from app.adapters.model_client import DeepSeekClient, ModelTransportError
from tests.model_support import ScriptedModel, final_json, response, tool_call
from tests.skeleton_support import frame, make_app, seed_org


def _counts(app) -> tuple[int, int]:
    with app.db.transaction() as tx:
        tasks = tx.execute("SELECT COUNT(*) AS c FROM invoice_task").fetchone()["c"]
        locks = tx.execute("SELECT COUNT(*) AS c FROM dedup_lock").fetchone()["c"]
    return tasks, locks


def _task(app, task_id):
    with app.db.transaction() as tx:
        return app.tasks.load(tx, task_id)


def test_chat_with_invoice_word_but_no_tool_call_creates_no_task(tmp_path):
    model = ScriptedModel([response("这个月一共开了 3 张，具体以台账为准。")])
    app = make_app(tmp_path, model=model)
    try:
        result = app.gateway.ingest(frame("这个月开了几张发票？顺便看看开票记录", msgid="s2-chat"))

        assert result.lane == "chat"
        assert result.task_id is None
        assert result.reply and "3 张" in result.reply.text
        assert _counts(app) == (0, 0)
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "s2-chat")
        assert ledger["lane"] == "chat"
        assert ledger["text"] is None
    finally:
        app.close()


def test_explicit_invoice_text_without_tool_call_stays_chat(tmp_path):
    """关键词不决定车道：文本再像开票指令，只要模型没发起 tool call 就是闲聊。"""
    model = ScriptedModel([response("我需要先确认一下，暂不调用开票工具。")])
    app = make_app(tmp_path, model=model)
    try:
        result = app.gateway.ingest(
            frame("给杭州测试贸易有限公司开一张 1000 元的数电普票", msgid="s2-no-tool")
        )

        assert result.lane == "chat"
        assert result.task_id is None
        assert _counts(app) == (0, 0)
    finally:
        app.close()


def test_tool_call_enters_transaction_and_amounts_are_code_computed(tmp_path):
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": "杭州测试贸易有限公司"}),)),
            final_json(
                action="create_invoice",
                customer_id="STUB-CUST-001",
                amount_yuan="1000",
                invoice_type="数电普票",
                item_name="服务费",
                # 模型故意给出错误的税额/不含税金额，必须被代码计算覆盖
                amount_total=1,
                tax_total=1,
            ),
        ]
    )
    app = make_app(tmp_path, model=model)
    try:
        seed_org(app)
        result = app.gateway.ingest(
            frame("帮杭州测试贸易有限公司开一张 1000 元的数电普票", msgid="s2-create")
        )

        assert result.lane == "transaction"
        assert result.task_id
        task = _task(app, result.task_id)
        assert task["state"] == "NEED_ORG"
        assert task["buyer_name"] == "杭州测试贸易有限公司"
        assert task["buyer_tax_no"] == "91330100MA2TEST01X"
        assert task["amount_with_tax"] == 100000
        assert task["tax_total"] == 5660        # 1000 元 × 6% 的价内税
        assert task["amount_total"] == 94340
        assert task["items"][0]["name"] == "服务费"
        assert task["parsed_by"] == "model"
        assert task["redact_applied"] is True
        assert len(task["model_input_hash"]) == 64
        assert len(task["model_output_hash"]) == 64
        assert task["tool_calls"] and task["tool_calls"][0]["tool"] == "search_customer"
        assert len(task["tool_calls"][0]["args_hash"]) == 64
        assert "主体待定" in result.reply.text
    finally:
        app.close()


def test_missing_amount_creates_need_clarify_with_specific_question(tmp_path):
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("search_customer", {"query": "杭州测试贸易有限公司"}),)),
            final_json(action="create_invoice", customer_id="STUB-CUST-001"),
        ]
    )
    app = make_app(tmp_path, model=model)
    try:
        result = app.gateway.ingest(
            frame("给杭州测试贸易有限公司开一张数电普票", msgid="s2-clarify")
        )

        assert result.lane == "transaction"
        assert result.task_id
        task = _task(app, result.task_id)
        assert task["state"] == "NEED_CLARIFY"
        assert task["amount_with_tax"] == 0
        assert task["items"] == []
        assert result.reply and "金额" in result.reply.text
        assert "1000 元" in result.reply.text
        assert "信息不足" not in result.reply.text
        assert _counts(app)[1] == 0
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "s2-clarify")
        assert ledger["task_id"] == result.task_id
    finally:
        app.close()


def test_fabricated_customer_is_blocked_before_task_creation(tmp_path):
    model = ScriptedModel(
        [
            response(
                tool_calls=(tool_call("search_customer", {"query": "不存在的科技有限公司"}),)
            ),
            final_json(
                action="create_invoice",
                buyer_name="不存在的科技有限公司",
                buyer_tax_no="91330100MA2FAKE01X",
                amount_yuan="1000",
                invoice_type="数电普票",
            ),
        ]
    )
    app = make_app(tmp_path, model=model)
    try:
        result = app.gateway.ingest(
            frame("给不存在的科技有限公司开一张 1000 元的发票", msgid="s2-fabricated")
        )

        assert result.accepted is False
        assert result.error_code == "MODEL_FACT_UNVERIFIED"
        assert result.task_id is None
        assert result.reply and "拦下" in result.reply.text
        assert _counts(app) == (0, 0)
        with app.db.transaction() as tx:
            ledger = app.ledger.by_event(tx, "s2-fabricated")
        assert ledger["decision"] == "rejected"
        assert ledger["decision_code"] == "MODEL_FACT_UNVERIFIED"
    finally:
        app.close()


def test_model_failure_is_relayed_verbatim_without_task(tmp_path):
    model = ScriptedModel([ModelTransportError("HTTP 504: upstream timeout")])
    app = make_app(tmp_path, model=model)
    try:
        result = app.gateway.ingest(frame("开一张发票", msgid="s2-model-fail"))

        assert result.accepted is False
        assert result.error_code == "MODEL_CALL_FAILED"
        assert result.reply and "HTTP 504: upstream timeout" in result.reply.text
        assert _counts(app) == (0, 0)
    finally:
        app.close()


def test_tool_failure_is_relayed_verbatim_without_task(tmp_path):
    model = ScriptedModel(
        [
            response(tool_calls=(tool_call("get_customer", {"customer_id": "STUB-CUST-999"}),)),
            final_json(
                action="create_invoice",
                customer_id="STUB-CUST-999",
                amount_yuan="1000",
                invoice_type="数电普票",
            ),
        ]
    )
    app = make_app(tmp_path, model=model)
    try:
        result = app.gateway.ingest(frame("按客户号 STUB-CUST-999 开票", msgid="s2-tool-fail"))

        assert result.accepted is False
        assert result.error_code == "MODEL_TOOL_FAILED"
        assert result.reply and "客户不存在：STUB-CUST-999" in result.reply.text
        assert _counts(app) == (0, 0)
    finally:
        app.close()


def test_model_key_is_resolved_from_ref_and_never_echoed(monkeypatch):
    class Provider:
        def __init__(self) -> None:
            self.refs: list[str] = []

        def get(self, ref: str) -> str:
            self.refs.append(ref)
            return "sk-test-secret"

    captured: dict[str, str] = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self) -> bytes:
            return json.dumps(
                {"choices": [{"message": {"content": "ok", "tool_calls": []}, "finish_reason": "stop"}]}
            ).encode("utf-8")

    def fake_urlopen(request, timeout):
        captured["authorization"] = request.get_header("Authorization")
        captured["url"] = request.full_url
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    provider = Provider()
    client = DeepSeekClient(
        endpoint="https://api.deepseek.com/v1",
        model_name="deepseek-chat",
        api_key_ref="model.api_key",
        provider=provider,
        timeout_ms=1000,
    )
    result = client.chat([{"role": "user", "content": "hi"}], [])

    assert result.content == "ok"
    assert provider.refs == ["model.api_key"]
    assert captured["authorization"] == "Bearer sk-test-secret"
    assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert "sk-test-secret" not in repr(client)


def test_model_key_is_scrubbed_from_transport_error(monkeypatch):
    class Provider:
        def get(self, ref: str) -> str:
            return "sk-echo-secret"

    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error":"sk-echo-secret"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    client = DeepSeekClient(
        endpoint="https://api.deepseek.com/v1",
        model_name="deepseek-chat",
        api_key_ref="model.api_key",
        provider=Provider(),
        timeout_ms=1000,
    )
    with pytest.raises(ModelTransportError) as excinfo:
        client.chat([{"role": "user", "content": "hi"}], [])

    assert "sk-echo-secret" not in str(excinfo.value)
    assert "HTTP 401" in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_model_endpoint_is_loaded_from_config(tmp_path):
    app = make_app(tmp_path, model=ScriptedModel([response("好")]))
    try:
        assert app.settings.model_provider == "deepseek"
        assert app.settings.model_endpoint == "https://api.deepseek.com/v1"
        assert app.settings.model_api_key_ref == "model.api_key"
    finally:
        app.close()
