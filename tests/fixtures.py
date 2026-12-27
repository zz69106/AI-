"""测试用脱敏样例数据（虚构，不含真实税号 / 账号 / 发票）。"""

from __future__ import annotations

import copy
from typing import Any, Mapping

TS = {
    "received": "2026-12-27T10:00:00+08:00",
    "parsed": "2026-12-27T10:00:10+08:00",
    "quoted": "2026-12-27T10:00:30+08:00",
    "drafted": "2026-12-27T10:00:40+08:00",
    "await": "2026-12-27T10:00:50+08:00",
    "submitting": "2026-12-27T10:02:00+08:00",
    "unknown": "2026-12-27T10:02:30+08:00",
    "wait_auth": "2026-12-27T10:01:00+08:00",
    "done": "2026-12-27T10:03:00+08:00",
    "need_org": "2026-12-27T10:00:20+08:00",
}

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
SHA_D = "d" * 64


def deep_set(target: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """按 ``a.b.c`` 路径写值，便于测试里改嵌套字段。"""
    parts = path.split(".")
    cursor: dict[str, Any] = target
    for part in parts[:-1]:
        cursor = cursor[part]
    cursor[parts[-1]] = value
    return target


def deep_del(target: dict[str, Any], path: str) -> dict[str, Any]:
    parts = path.split(".")
    cursor: dict[str, Any] = target
    for part in parts[:-1]:
        cursor = cursor[part]
    cursor.pop(parts[-1], None)
    return target


def session_event(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "session_event/1",
        "event_id": "msgid_20261227_0001",
        "trace_id": "trace-0001",
        "source": "ws",
        "msg_type": "text",
        "corpid": "ww_demo_corp",
        "agent_id": "1000002",
        "chat_id": "chat_group_01",
        "chat_type": "group",
        "chat_name": "示例客户服务群",
        "user_id": "user_zhangsan",
        "user_name": "张三",
        "text": "给示例客户开 1000 元技术服务费",
        "attachments": [],
        "received_at": TS["received"],
        "reply": {
            "mode": "passive",
            "token": "reply_token_demo",
            "expire_at": "2026-12-27T10:05:00+08:00",
        },
        "idempotency_key": "ww_demo_corp:chat_group_01:msgid_20261227_0001",
        "degraded": False,
        "raw_hash": SHA_A,
    }
    payload.update(overrides)
    return copy.deepcopy(payload)


def items() -> list[dict[str, Any]]:
    return [
        {
            "line_no": 1,
            "name": "技术服务费",
            "spec": "标准",
            "unit": "次",
            "qty": 1,
            "unit_price": 100000,
            "tax_rate": 0.06,
            "amount": 100000,
            "tax_amount": 6000,
            "policy_flag": "none",
        }
    ]


def invoice_task(**overrides: Any) -> dict[str, Any]:
    """默认：PARSED，主体已绑定。"""
    payload: dict[str, Any] = {
        "schema_version": "invoice_task/1",
        "task_id": "3f2a1c9e-0b7d-4e5a-9c1d-2b3a4c5d6e7f",
        "trace_id": "trace-0001",
        "event_id": "msgid_20261227_0001",
        "tenant_id": "tenant_demo",
        "org_id": "org_demo_01",
        "org_bound_at": TS["parsed"],
        "org_source": "private_chat",
        "seller_name": "示例科技（上海）有限公司",
        "seller_tax_no": "91310000MA1FL0DEMO",
        "invoice_type": "数电普票",
        "buyer_name": "示例客户有限公司",
        "buyer_tax_no": "91320000MA1FL0BUY1",
        "buyer_source": "profile",
        "items": items(),
        "amount_total": 100000,
        "tax_total": 6000,
        "amount_with_tax": 106000,
        "raw_command": "给示例客户开 1000 元技术服务费",
        "parsed_by": "model",
        "model_confidence": 0.93,
        "redact_applied": True,
        "state": "PARSED",
        "state_history": [
            {"state": "RECEIVED", "at": TS["received"], "by": "M1"},
            {"state": "PARSED", "at": TS["parsed"], "by": "M2", "reason": "槽位齐"},
        ],
        "degraded": False,
        "confirm_mode": "always",
        "attempt": 0,
        "max_attempt": 3,
        "model_input_hash": SHA_A,
        "model_output_hash": SHA_B,
        "tool_calls": [
            {
                "tool": "lemon_parse",
                "args_hash": SHA_C,
                "result_code": "INV-2001",
                "at": TS["parsed"],
                "ms": 120,
            }
        ],
        "archive_state": "PENDING",
        "created_at": TS["received"],
        "updated_at": TS["parsed"],
        "terminal_at": None,
    }
    payload.update(overrides)
    return copy.deepcopy(payload)


def _with_history(task: dict[str, Any], transitions: list[tuple[str, str, str]]) -> dict[str, Any]:
    for state, at, by in transitions:
        task["state_history"].append({"state": state, "at": at, "by": by})
    task["state"] = transitions[-1][0]
    task["updated_at"] = transitions[-1][1]
    return task


def quoted_task(**overrides: Any) -> dict[str, Any]:
    task = invoice_task()
    _with_history(task, [("QUOTED", TS["quoted"], "M3")])
    task["quote_id"] = "QUOTE-20261227-0001"
    task["quote_result"] = {"amount_with_tax": 106000, "tax_total": 6000, "checked": True}
    task.update(overrides)
    return copy.deepcopy(task)


def submitted_task(**overrides: Any) -> dict[str, Any]:
    task = quoted_task()
    _with_history(
        task,
        [
            ("DRAFTED", TS["drafted"], "M3"),
            ("AWAIT_CONFIRM", TS["await"], "M2"),
            ("SUBMITTING", TS["submitting"], "M2"),
        ],
    )
    task["draft_ref"] = "draft_001"
    task["remote_task_file"] = "lemon_task_0001"
    task.update(overrides)
    return copy.deepcopy(task)


def succeeded_task(**overrides: Any) -> dict[str, Any]:
    task = submitted_task()
    _with_history(task, [("SUCCEEDED", TS["done"], "M3")])
    task.update(
        {
            "terminal_at": TS["done"],
            "invoice_no": "24310000000012345678",
            "invoice_date": "2026-12-27",
            "pdf_path": "2026/12/24310000000012345678.pdf",
            "pdf_sha256": SHA_D,
            "archive_state": "ARCHIVED",
        }
    )
    task.update(overrides)
    return copy.deepcopy(task)


def unknown_task(**overrides: Any) -> dict[str, Any]:
    task = submitted_task()
    _with_history(task, [("UNKNOWN", TS["unknown"], "M3")])
    task["last_error_code"] = "LM-5002"
    task.update(overrides)
    return copy.deepcopy(task)


def wait_auth_task(**overrides: Any) -> dict[str, Any]:
    task = quoted_task()
    _with_history(
        task,
        [
            ("DRAFTED", TS["drafted"], "M3"),
            ("AWAIT_CONFIRM", TS["await"], "M2"),
            ("WAIT_AUTH", TS["wait_auth"], "M2"),
        ],
    )
    task["draft_ref"] = "draft_001"
    task["suspend"] = {
        "reason": "WAIT_AUTH",
        "since": TS["wait_auth"],
        "resume_deadline": "2026-12-27T10:31:00+08:00",
        "attempts": 0,
    }
    task.update(overrides)
    return copy.deepcopy(task)


def need_org_task(**overrides: Any) -> dict[str, Any]:
    task = invoice_task()
    _with_history(task, [("NEED_ORG", TS["need_org"], "M2")])
    task["org_id"] = None
    task.pop("org_bound_at", None)
    task.pop("org_source", None)
    task["org_pending"] = {
        "since": TS["need_org"],
        "expire_at": "2026-12-27T10:30:20+08:00",
    }
    task.update(overrides)
    return copy.deepcopy(task)


def auth_state(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "auth_state/1",
        "provider": "lemon",
        "state": "VALID",
        "session_id": "sess_demo_001",
        "chrome_profile_id": "profile_lemon_01",
        "cdp_port": 9222,
        "launched_at": "2026-12-27T08:00:00+08:00",
        "cookie_expires_at": "2026-12-27T20:00:00+08:00",
        "last_probe_at": "2026-12-27T10:00:00+08:00",
        "last_probe_result": "ok",
        "relogin": {
            "attempt": 0,
            "started_at": "2026-12-27T08:00:00+08:00",
            "finished_at": "2026-12-27T08:00:30+08:00",
            "result": "skipped",
        },
        "ticket": {
            "request_id": "req_001",
            "channel": "sms",
            "requested_at": "2026-12-27T09:50:00+08:00",
            "delivered_at": "2026-12-27T09:50:20+08:00",
            "confirmed_by": "user_zhangsan",
            "confirmed_at": "2026-12-27T09:51:00+08:00",
            "code_present": True,
            "code_ttl_sec": 300,
            "confirm_dialog": {
                "masked_hint": "已收到 1 条验证码",
                "org_name": "示例科技（上海）有限公司",
                "requester_name": "张三",
                "requested_at": "2026-12-27T09:50:00+08:00",
            },
        },
        "risk_level": "normal",
        "degrade_policy": "auto_relogin_then_wait_auth",
        "trace_id": "trace-0002",
    }
    payload.update(overrides)
    return copy.deepcopy(payload)


def config(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "config/1",
        "tenant_id": "tenant_demo",
        "agency": {"name": "示例代理记账有限公司", "contact": "王会计"},
        "wecom": {
            "corpid": "ww_demo_corp",
            "agent_id": "1000002",
            "secret_ref": "dpapi://wecom/secret",
            "ws_endpoint": "wss://ws.example.invalid/wecom",
        },
        "model": {
            "provider": "deepseek",
            "endpoint": "https://api.example.invalid/v1",
            "model_name": "deepseek-chat",
            "api_key_ref": "dpapi://model/api-key",
            "timeout_ms": 30000,
            "max_rounds": 6,
            "redact_policy": {
                "tax_no": True,
                "buyer_name": True,
                "placeholder_map_ref": "local://redact/map",
            },
        },
        "invoice": {
            "default_type": "数电普票",
            "tax_rate_policy": {},
            "max_amount_per_invoice": 10000000,
            "daily_limit": 50000000,
            "require_quote": True,
            "confirm_mode": "always",
            "authorized_confirmer_ids": ["user_zhangsan", "user_lisi"],
        },
        "storage": {
            "mode": "K1",
            "local_runtime": {
                "path": "D:/invoice/runtime.db",
                "mode": "read_write",
                "integrity_check_cron": "daily",
                "wal": True,
            },
            "local_archive": {
                "path": "D:/invoice/archive",
                "layout": "by_year",
                "pdfa": True,
                "store_ofd": True,
                "store_xml": True,
                "immutable_append": True,
            },
            "backup": {
                "enabled": True,
                "daily_incremental_at": "02:00",
                "weekly_full_at": "SUN 03:00",
                "target_ref": "dpapi://backup/target",
                "encrypt": "aes-256-gcm",
                "key_ref": "dpapi://backup/key",
                "retention_full_weeks": 8,
                "offline_copy": True,
                "media_count": 2,
                "media_rotate": "weekly",
                "verify_after_write": True,
                "freeze_after_days": 14,
                "resume_on_success": True,
                "key_custody": {
                    "copies": 2,
                    "holder": ["张三", "李四"],
                    "location": "机构保险柜",
                    "handover_doc_ref": "local://custody/doc-001",
                },
            },
            "capacity": {
                "disk_min_free_pct": 10,
                "disk_warn_pct": 20,
                "archive_compress_after_years": 1,
                "doc_retention_years": 10,
                "archive_retention_years": 30,
                "emergency_release": True,
            },
        },
        "auth": {
            "cdp_port": 9222,
            "chrome_path": "C:/Program Files/Google/Chrome/Application/chrome.exe",
            "ticket": {
                "receiver_endpoint": "http://127.0.0.1:8001/sms",
                "hmac_key_ref": "dpapi://sms/hmac",
                "ip_allowlist": ["127.0.0.1"],
                "access_log": {"uri": False, "query": False, "body": False},
            },
            "sms_device": {"model": "Air724UG", "endpoint": "serial://COM3"},
        },
        "ops": {
            "alert": {
                "disk_warn_pct": 20,
                "disk_block_pct": 10,
                "channel": "wecom_robot",
                "webhook_ref": "dpapi://wecom/webhook",
                "daily_digest_at": "09:30",
                "on_events": ["BACKUP_FAIL", "DISK_BLOCK"],
            },
            "telemetry": {"enabled": False, "allowed_fields": ["error_code"]},
        },
        "security": {
            "secret_rotation_days": 90,
            "config_signature": {
                "required": True,
                "algo": "hmac-sha256",
                "key_ref": "dpapi://config/sign",
                "signed_at": "2026-12-27T09:00:00+08:00",
            },
            "config_approval": {
                "channel": "local_approval",
                "approver_ids": ["user_admin"],
                "log_ref": "local://approval/log",
            },
        },
    }
    payload.update(overrides)
    return copy.deepcopy(payload)


def ticket(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "org_select_ticket/1",
        "ticket_id": "tkt_5f3c9a1e7b2d4c6f8a0b1c2d3e4f5a6b",
        "user_id": "user_zhangsan",
        "task_ref": "task_20261227_abcdef",
        "org_id": "org_demo_01",
        "tenant_id": "tenant_demo",
        "issued_at": "2026-12-27T10:00:00+08:00",
        "expire_at": "2026-12-27T10:05:00+08:00",
        "state": "issued",
        "issued_by": "user_zhangsan",
        "task_digest": {
            "buyer_name": "示例客户有限公司",
            "amount_with_tax": 106000,
            "task_ref_tail6": "abcdef",
        },
        "source": "private_chat",
        "chat_id_at_issue": "chat_group_01",
    }
    payload.update(overrides)
    return copy.deepcopy(payload)


def redeemed_ticket(**overrides: Any) -> dict[str, Any]:
    payload = ticket(
        state="redeemed",
        redeemed_at="2026-12-27T10:01:00+08:00",
        redeemed_by="user_zhangsan",
        redeem_mode="self",
    )
    payload.update(overrides)
    return copy.deepcopy(payload)


def org_catalog() -> dict[str, list[str]]:
    return {"tenant_demo": ["org_demo_01", "org_demo_02"]}


def rules(exc: Exception) -> set[str]:
    return {issue.rule for issue in getattr(exc, "issues", ())}


def pointers(exc: Exception) -> set[str]:
    return {issue.pointer for issue in getattr(exc, "issues", ())}


def error_codes(exc: Exception) -> set[str]:
    return {issue.error_code for issue in getattr(exc, "issues", ()) if issue.error_code}


def cp(value: Mapping[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(dict(value))
