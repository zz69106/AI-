"""S4：三个只读工具的真柠檬云实现（全部 mock 子进程，不连任何真实服务）。

覆盖要求里点名的脏情况：超时、非零退出码、返回体缺字段；另外覆盖 42902 限流、
进程启动失败重试、节流与 5 分钟缓存、API Key 只走 ref 且回显被擦除、confirm 默认禁用。
"""

from __future__ import annotations

import json
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from app.adapters.invoice_tools_lemon import (
    LemonInvoiceTools,
    check_uscc,
    normalize_customers,
    normalize_search_payload,
)
from app.adapters.invoice_tools_stub import StubInvoiceTools
from app.adapters.lemon_cli import LemonCli, LemonCliConfig, parse_stdout_json
from app.errors import AppError
from tests.skeleton_support import make_app, write_config, clock

VALID_USCC = "91350100M000100Y43"      # GB 32100 校验位合法（合成样例）
BAD_CHECK_USCC = "91350100M000100Y44"  # 同格式但校验位错
NOT_IN_CHARSET = "91350100M000100Y4S"  # S 不在字符集内

SEARCH_JSON = json.dumps(
    {"enterpriseList": [{"enterpriseName": "杭州示例客户有限公司", "uscc": VALID_USCC}]},
    ensure_ascii=False,
)

FIXTURES = Path(__file__).parent / "fixtures" / "lemon"


def real_payload(name: str) -> str:
    """真机样本原文（CLI 0.1.17 ``issue-search-enterprise --query``）。"""
    return (FIXTURES / name).read_text(encoding="utf-8")


class Proc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Provider:
    def __init__(self, value: str = "sk-lemon-test") -> None:
        self.value = value
        self.refs: list[str] = []

    def get(self, ref: str) -> str:
        self.refs.append(ref)
        if self.value is None:
            raise AppError("CFG-5001", "环境变量不存在")
        return self.value


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def cli_config(tmp_path, **overrides) -> LemonCliConfig:
    launcher = tmp_path / "skill-launcher.exe"
    launcher.write_text("bin", encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    values = {
        "launcher_path": str(launcher),
        "runtime_dir": str(runtime),
        "workspace_dir": str(tmp_path / "ws"),
        "cache_dir": str(tmp_path / "cache"),
        "api_key_ref": "lemon.api_key",
        "throttle_seconds": 0.0,
        "cache_ttl_seconds": 300,
        "timeout_seconds": 5,
    }
    values.update(overrides)
    return LemonCliConfig(**values)


def make_tools(tmp_path, responses, *, throttle=0.0, ttl=300, confirm=False, provider=None):
    """``responses``：按顺序消费的 ``Proc`` 或异常；返回 (tools, 观测面)。"""
    queue = list(responses)
    spawns: list[list[str]] = []
    sleeps: list[float] = []
    fake_clock = FakeClock()

    def spawn(cmd, **kwargs):
        spawns.append([str(item) for item in cmd])
        if not queue:
            raise AssertionError("子进程被调用的次数超出预期")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    active_provider = provider if provider is not None else Provider()
    cli = LemonCli(
        cli_config(tmp_path, throttle_seconds=throttle, cache_ttl_seconds=ttl),
        provider=active_provider,
        spawn=spawn,
        sleep=sleeps.append,
        monotonic=fake_clock,
    )
    tools = LemonInvoiceTools(
        cli=cli, tax_rate=Decimal("0.06"), confirm_enabled=confirm
    )
    return tools, {
        "spawns": spawns,
        "sleeps": sleeps,
        "provider": active_provider,
        "clock": fake_clock,
    }


# ---------------------------------------------------------------------------
# 正常路径：换的是数据来源，不是工具契约
# ---------------------------------------------------------------------------


def test_search_customer_returns_normalized_facts_and_caches(tmp_path):
    tools, seen = make_tools(tmp_path, [Proc(stdout=SEARCH_JSON)])
    first = tools.call("search_customer", {"query": "杭州示例客户有限公司"})
    second = tools.call("search_customer", {"query": "杭州示例客户有限公司"})

    assert first.ok is True
    assert first.payload["provider"] == "lemon-cli"
    assert first.payload["customers"] == [
        {
            "customer_id": VALID_USCC,
            "buyer_name": "杭州示例客户有限公司",
            "buyer_tax_no": VALID_USCC,
        }
    ]
    assert second.payload == first.payload
    assert len(seen["spawns"]) == 1, "5 分钟缓存命中，不应重复调 CLI"
    assert seen["provider"].refs == ["lemon.api_key"]
    assert "sk-lemon-test" not in json.dumps(first.payload, ensure_ascii=False)


def test_customer_tool_specs_are_identical_to_stub(tmp_path):
    tools, _ = make_tools(tmp_path, [])
    assert tools.specs() == StubInvoiceTools().specs()


def test_throttle_waits_between_two_cli_calls(tmp_path):
    tools, seen = make_tools(
        tmp_path,
        [Proc(stdout=SEARCH_JSON), Proc(stdout=SEARCH_JSON)],
        throttle=3.0,
    )
    tools.call("search_customer", {"query": "甲公司"})
    tools.call("search_customer", {"query": "乙公司"})

    assert len(seen["spawns"]) == 2
    assert seen["sleeps"] == [3.0], "两次调用之间至少间隔 throttle_seconds"


def test_cache_expires_after_ttl(tmp_path):
    tools, seen = make_tools(tmp_path, [Proc(stdout=SEARCH_JSON), Proc(stdout=SEARCH_JSON)])
    tools.call("search_customer", {"query": "甲公司"})
    seen["clock"].advance(301)
    tools.call("search_customer", {"query": "甲公司"})
    assert len(seen["spawns"]) == 2


def test_stdout_json_tolerates_leading_chatter():
    payload = parse_stdout_json('提示：正在查询…\n{"a": {"b": 1}}\n完成')
    assert payload == {"a": {"b": 1}}
    assert parse_stdout_json("没有 JSON") is None


def test_normalize_customers_drops_rows_without_tax_no():
    customers, shaped, rows = normalize_customers(
        {"data": {"records": [{"name": "缺税号公司"}, {"name": "完整公司", "taxNo": VALID_USCC}]}}
    )
    assert shaped is True
    assert rows == 2
    assert customers == [
        {"customer_id": VALID_USCC, "buyer_name": "完整公司", "buyer_tax_no": VALID_USCC}
    ]


# ---------------------------------------------------------------------------
# 真机样本（CLI 0.1.17）：candidates / selected_candidate / candidate_count
# ---------------------------------------------------------------------------


def test_real_unique_candidate_is_normalized(tmp_path):
    """唯一命中：candidates 一条，selected_candidate 也是它。"""
    tools, seen = make_tools(
        tmp_path, [Proc(stdout=real_payload("search_enterprise_unique.json"))]
    )
    result = tools.call("search_customer", {"query": "昌邑德勤企业管理有限公司"})

    assert result.ok is True, result.payload
    assert result.payload["customers"] == [
        {
            "customer_id": "9137078606590107X6",
            "buyer_name": "昌邑德勤企业管理有限公司",
            "buyer_tax_no": "9137078606590107X6",
        }
    ]
    assert result.payload["matched"] == 1
    assert result.payload["candidate_count"] == 1
    assert result.payload["message"] == "查询到唯一企业，已可默认选择"
    assert result.payload["needs_user_selection"] is False
    assert len(seen["spawns"]) == 1


def test_real_many_candidates_passes_needs_user_selection(tmp_path):
    """多候选：needs_user_selection=true 必须透传，且以 candidates 列表为准。

    样本在请求里被省略为 ``...``，fixture 只保留原文可见的两条候选与声明数 19，
    不虚构被省略的 17 条。
    """
    tools, _ = make_tools(
        tmp_path, [Proc(stdout=real_payload("search_enterprise_many.json"))]
    )
    result = tools.call("search_customer", {"query": "德勤"})

    assert result.ok is True, result.payload
    assert [item["buyer_name"] for item in result.payload["customers"]] == [
        "德勤有限公司",
        "意德勤有限公司",
    ]
    assert [item["buyer_tax_no"] for item in result.payload["customers"]] == [
        "39923110",
        "38726040",
    ]
    assert result.payload["candidate_count"] == 19
    assert result.payload["needs_user_selection"] is True


def test_real_empty_payload_is_valid_not_lm4003(tmp_path):
    """candidate_count=0 / candidates=[] 是合法「查无此人」，带 message 返回空列表。"""
    tools, _ = make_tools(
        tmp_path, [Proc(stdout=real_payload("search_enterprise_empty.json"))]
    )
    result = tools.call("search_customer", {"query": "潍坊市辛西数字科技有限公司"})

    assert result.ok is True
    assert result.payload["customers"] == []
    assert result.payload["matched"] == 0
    assert result.payload["candidate_count"] == 0
    assert result.payload["message"] == "未查询到企业信息"
    assert result.payload["needs_user_selection"] is False
    assert "error_code" not in result.payload, "查无此人不是 LM-4003"


def test_selected_candidate_is_fallback_when_candidates_missing():
    result = normalize_search_payload(
        {
            "candidate_count": 1,
            "candidates": [],
            "selected_candidate": {"name": "昌邑德勤企业管理有限公司", "uscc": "9137078606590107X6"},
            "needs_user_selection": False,
        }
    )

    assert result.shaped is True
    assert result.customers == [
        {
            "customer_id": "9137078606590107X6",
            "buyer_name": "昌邑德勤企业管理有限公司",
            "buyer_tax_no": "9137078606590107X6",
        }
    ]


def test_real_candidates_take_priority_over_legacy_aliases():
    result = normalize_search_payload(
        {
            "enterpriseList": [{"enterpriseName": "旧别名公司", "uscc": "39923110"}],
            "candidates": [
                {"name": "昌邑德勤企业管理有限公司", "uscc": "9137078606590107X6"}
            ],
        }
    )

    assert [item["buyer_name"] for item in result.customers] == ["昌邑德勤企业管理有限公司"]


# ---------------------------------------------------------------------------
# 脏情况 1：超时绝不当成功
# ---------------------------------------------------------------------------


def test_timeout_is_failure_not_success(tmp_path):
    tools, seen = make_tools(tmp_path, [subprocess.TimeoutExpired(cmd="launcher", timeout=5)])
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    payload = result.payload
    assert payload["error_code"] == "LM-4001"
    assert payload["retryable"] is True
    assert payload["retry_after_seconds"] == 30
    assert "不得视为成功" in payload["error"]
    assert payload.get("customers") is None, "超时不得返回任何客户事实"
    assert len(seen["spawns"]) == 1, "超时不自动重试（避免把单次 120s 拖成 240s）"


# ---------------------------------------------------------------------------
# 脏情况 2：非零退出码
# ---------------------------------------------------------------------------


def test_nonzero_exit_maps_to_lm_4002(tmp_path):
    tools, _ = make_tools(tmp_path, [Proc(returncode=2, stdout="", stderr="launcher: bad runtime")])
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    assert result.payload["error_code"] == "LM-4002"
    assert result.payload["retryable"] is False
    assert "退出码 2" in result.payload["error"]
    assert "bad runtime" in result.payload["error"]


# ---------------------------------------------------------------------------
# 脏情况 3：返回体缺字段 / 不是 JSON
# ---------------------------------------------------------------------------


def test_missing_fields_maps_to_lm_4003(tmp_path):
    payload = json.dumps({"enterpriseList": [{"enterpriseName": "只有名称没有税号"}]}, ensure_ascii=False)
    tools, _ = make_tools(tmp_path, [Proc(stdout=payload)])
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    assert result.payload["error_code"] == "LM-4003"
    assert "缺少名称或税号" in result.payload["error"]


def test_non_json_output_maps_to_lm_4003(tmp_path):
    tools, _ = make_tools(tmp_path, [Proc(stdout="<html>gateway error</html>")])
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    assert result.payload["error_code"] == "LM-4003"
    assert "不是 JSON" in result.payload["error"]


def test_empty_result_is_valid_not_an_error(tmp_path):
    tools, _ = make_tools(tmp_path, [Proc(stdout='{"enterpriseList": []}')])
    result = tools.call("search_customer", {"query": "查无此客户"})

    assert result.ok is True
    assert result.payload["customers"] == []
    assert result.payload["matched"] == 0


# ---------------------------------------------------------------------------
# 42902 限流：单独错误码，不自动立刻重试
# ---------------------------------------------------------------------------


def test_rate_limit_maps_to_lm_4004_without_auto_retry(tmp_path):
    tools, seen = make_tools(
        tmp_path, [Proc(stdout='{"message":"重复请求过于频繁(42902)","code":42902}')]
    )
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    assert result.payload["error_code"] == "LM-4004"
    assert result.payload["retryable"] is True
    assert result.payload["retry_after_seconds"] == 60
    assert "不是开票失败" in result.payload["error"]
    assert len(seen["spawns"]) == 1


# ---------------------------------------------------------------------------
# 网络/进程启动失败：自动重试一次
# ---------------------------------------------------------------------------


def test_spawn_failure_retries_once_then_succeeds(tmp_path):
    tools, seen = make_tools(tmp_path, [OSError("WinError 2 找不到文件"), Proc(stdout=SEARCH_JSON)])
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is True
    assert len(seen["spawns"]) == 2
    assert seen["sleeps"] == [3]


def test_spawn_failure_twice_maps_to_lm_4007(tmp_path):
    tools, seen = make_tools(tmp_path, [OSError("boom"), OSError("boom")])
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    assert result.payload["error_code"] == "LM-4007"
    assert result.payload["retryable"] is True
    assert len(seen["spawns"]) == 2


# ---------------------------------------------------------------------------
# API Key：只走 ref，命令里带、错误文本里擦
# ---------------------------------------------------------------------------


def test_api_key_comes_from_ref_and_is_scrubbed_from_errors(tmp_path):
    tools, seen = make_tools(
        tmp_path, [Proc(returncode=1, stdout="", stderr="auth failed for sk-lemon-test")]
    )
    result = tools.call("search_customer", {"query": "甲公司"})

    assert seen["provider"].refs == ["lemon.api_key"]
    assert "sk-lemon-test" in seen["spawns"][0], "Key 只应出现在子进程 argv 里"
    assert "sk-lemon-test" not in result.payload["error"]
    assert "***" in result.payload["error"]


def test_missing_secret_provider_maps_to_lm_4005(tmp_path):
    tools, seen = make_tools(tmp_path, [], provider=None)
    tools.cli._provider = None  # 模拟无凭据通道（非 Windows / 未开 --allow-env-secrets）
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    assert result.payload["error_code"] == "LM-4005"
    assert seen["spawns"] == []


def test_unsettled_launcher_path_maps_to_lm_4005(tmp_path):
    tools, seen = make_tools(tmp_path, [])
    tools.cli.config = cli_config(tmp_path, launcher_path=str(tmp_path / "不存在.exe"))
    result = tools.call("search_customer", {"query": "甲公司"})

    assert result.ok is False
    assert result.payload["error_code"] == "LM-4005"
    assert "launcher 不存在" in result.payload["error"]
    assert seen["spawns"] == []


# ---------------------------------------------------------------------------
# 查税号 / 试算
# ---------------------------------------------------------------------------


def test_get_customer_reuses_cached_search_result(tmp_path):
    tools, seen = make_tools(tmp_path, [Proc(stdout=SEARCH_JSON)])
    tools.call("search_customer", {"query": "杭州示例客户有限公司"})
    result = tools.call("get_customer", {"customer_id": VALID_USCC})

    assert result.ok is True
    assert result.payload["customer"]["buyer_tax_no"] == VALID_USCC
    assert result.payload["tax_no_valid"] is True
    assert len(seen["spawns"]) == 1, "缓存命中时不再打一次 CLI"


def test_get_customer_by_uscc_uses_enterprise_search_query(tmp_path):
    """税号回查与 search_customer 同一入参形状：issue-search-enterprise --query <uscc>。"""
    tools, seen = make_tools(
        tmp_path, [Proc(stdout=real_payload("search_enterprise_unique.json"))]
    )
    result = tools.call("get_customer", {"customer_id": "9137078606590107X6"})

    assert result.ok is True, result.payload
    assert result.payload["customer"]["buyer_name"] == "昌邑德勤企业管理有限公司"
    assert result.payload["tax_no_valid"] is True

    argv = seen["spawns"][0]
    start = argv.index("issue-search-enterprise")
    assert argv[start : start + 3] == ["issue-search-enterprise", "--query", "9137078606590107X6"]
    assert "--uscc" not in argv and "--tax-no" not in argv, "不猜官方 CLI 没有的入参名"


def test_get_customer_rejects_bad_checksum(tmp_path):
    payload = json.dumps({"enterpriseList": [{"enterpriseName": "甲公司", "uscc": BAD_CHECK_USCC}]})
    tools, seen = make_tools(tmp_path, [Proc(stdout=payload)])
    tools.call("search_customer", {"query": "甲公司"})
    result = tools.call("get_customer", {"customer_id": BAD_CHECK_USCC})

    assert result.ok is False
    assert result.payload["error_code"] == "LEMON_TAX_NO_INVALID"
    assert "校验位不匹配" in result.payload["error"]
    assert len(seen["spawns"]) == 1


def test_get_customer_not_found_does_not_fabricate(tmp_path):
    tools, _ = make_tools(tmp_path, [Proc(stdout='{"enterpriseList": []}')])
    result = tools.call("get_customer", {"customer_id": VALID_USCC})

    assert result.ok is False
    assert result.payload["error_code"] == "LEMON_CUSTOMER_NOT_FOUND"
    assert "customer" not in result.payload


def test_quote_invoice_amounts_are_computed_by_code(tmp_path):
    tools, seen = make_tools(tmp_path, [Proc(stdout=SEARCH_JSON)])
    tools.call("search_customer", {"query": "杭州示例客户有限公司"})
    result = tools.call(
        "quote_invoice",
        {
            "customer_id": VALID_USCC,
            "amount_yuan": "1000",
            "invoice_type": "数电普票",
            "item_name": "服务费",
            # 模型/CLI 给的金额一律不采信
            "amount_total": 1,
            "tax_total": 1,
        },
    )

    assert result.ok is True
    payload = result.payload
    assert payload["amount_with_tax"] == 100000
    assert payload["tax_total"] == 5660
    assert payload["amount_total"] == 94340
    assert payload["quote_id"].startswith("LM-Q-")
    assert payload["provider"] == "lemon-cli"
    assert payload["tax_no_valid"] is True
    assert len(seen["spawns"]) == 1


def test_quote_invoice_rejects_bad_amount_and_invoice_type(tmp_path):
    tools, seen = make_tools(tmp_path, [Proc(stdout=SEARCH_JSON)])
    tools.call("search_customer", {"query": "杭州示例客户有限公司"})

    bad_amount = tools.call(
        "quote_invoice",
        {"customer_id": VALID_USCC, "amount_yuan": "一千块", "invoice_type": "数电普票"},
    )
    bad_type = tools.call(
        "quote_invoice",
        {"customer_id": VALID_USCC, "amount_yuan": "1000", "invoice_type": "增值税专用发票"},
    )
    assert bad_amount.ok is False
    assert bad_amount.payload["error_code"] == "LEMON_AMOUNT_INVALID"
    assert bad_type.ok is False
    assert bad_type.payload["error_code"] == "LEMON_ARGS_INVALID"
    assert len(seen["spawns"]) == 1


def test_uscc_check_accepts_valid_and_rejects_bad():
    assert check_uscc(VALID_USCC) == (True, "ok")
    assert check_uscc(VALID_USCC.lower())[0] is True
    assert check_uscc(BAD_CHECK_USCC)[0] is False
    assert check_uscc(NOT_IN_CHARSET)[0] is False
    assert check_uscc("123")[0] is False


# ---------------------------------------------------------------------------
# 真提交：只有接口与开关，默认禁用
# ---------------------------------------------------------------------------


def test_confirm_is_disabled_by_default(tmp_path):
    tools, seen = make_tools(tmp_path, [])
    with pytest.raises(AppError) as excinfo:
        tools.confirm_invoice(task_file=str(tmp_path / "task.json"))

    assert excinfo.value.code == "LM-4006"
    assert seen["spawns"] == [], "禁用时绝不启动 CLI"


def test_confirm_switch_on_still_not_implemented(tmp_path):
    tools, seen = make_tools(tmp_path, [], confirm=True)
    with pytest.raises(AppError) as excinfo:
        tools.confirm_invoice(task_file=str(tmp_path / "task.json"))

    assert excinfo.value.code == "LEMON_CONFIRM_NOT_IMPLEMENTED"
    assert seen["spawns"] == []


# ---------------------------------------------------------------------------
# 配置开关：默认 stub，切 real 才换实现
# ---------------------------------------------------------------------------


def test_default_mode_is_stub_and_boot_uses_stub_tools(tmp_path):
    app = make_app(tmp_path)
    try:
        assert app.settings.lemon_mode == "stub"
        assert isinstance(app.invoice_tools, StubInvoiceTools)
        assert app.invoice_tools.health()["mode"] == "stub"
    finally:
        app.close()


def test_real_mode_requires_paths(tmp_path):
    def patch(document):
        document["lemon"] = {"mode": "real", "launcher_path": "", "api_key_ref": "lemon.api_key"}

    config_path, key_path = write_config(tmp_path, patch=patch)
    with pytest.raises(AppError) as excinfo:
        make_app(tmp_path, patch=patch)

    assert excinfo.value.code == "CFG-5002"
    assert "lemon.mode=real" in excinfo.value.message


def test_real_mode_boots_lemon_tools_from_config(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOICE_SECRET_LEMON_API_KEY", "sk-test-in-memory")
    launcher = tmp_path / "launcher.exe"
    launcher.write_text("bin", encoding="utf-8")
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)

    def patch(document):
        document["lemon"] = {
            "mode": "real",
            "launcher_path": str(launcher),
            "runtime_dir": str(runtime),
            "workspace_dir": str(tmp_path / "ws"),
            "cache_dir": str(tmp_path / "cache"),
            "api_key_ref": "lemon.api_key",
            "throttle_seconds": 0,
            "cache_ttl_seconds": 300,
            "timeout_seconds": 30,
            "allow_confirm": False,
        }

    app = make_app(tmp_path, allow_env_secrets=True, patch=patch)
    try:
        assert isinstance(app.invoice_tools, LemonInvoiceTools)
        health = app.invoice_tools.health()
        assert health["ok"] is True, health["issues"]
        assert health["confirm_enabled"] is False
        assert app.settings.lemon_target_version == "0.1.10"
        assert app.settings.lemon_workspace_dir == str(tmp_path / "ws")
    finally:
        app.close()


def test_lemon_tool_cli_runs_one_readonly_tool(tmp_path, monkeypatch, capsys):
    import app.cli as cli
    import app.main as main

    fake_tools, _ = make_tools(tmp_path, [Proc(stdout=SEARCH_JSON)])
    monkeypatch.setattr(main, "build_invoice_tools", lambda settings, provider: fake_tools)
    config_path, key_path = write_config(tmp_path)

    code = cli.main(
        [
            "lemon-tool",
            "--config",
            str(config_path),
            "--key-file",
            str(key_path),
            "--name",
            "search_customer",
            "--args",
            '{"query": "杭州示例客户有限公司"}',
        ]
    )
    printed = json.loads(capsys.readouterr().out)

    assert code == 0
    assert printed["ok"] is True
    assert printed["lemon_mode"] == "stub"
    assert printed["payload"]["customers"][0]["buyer_tax_no"] == VALID_USCC
