"""v3.0 契约校验模块（路线图 §3）。

对外入口：

- ``validate(payload)``：按 ``schema_version`` 分派，先跑 JSON Schema（Draft 2020-12），
  再跑契约级语义规则；有问题抛 ``ContractValidationError``。
- ``collect_issues(payload)``：同上，但不抛异常，返回 ``Issue`` 列表。
- ``validate_task_transition(prev_state, next_state, task)``：状态机单点校验。
- ``validate_task_update(previous, updated)``：``org_id`` 不可变 + 终态列级可写性。
- ``compute_lock_key(...)`` / ``normalize_buyer_tax_no(...)``：锁键口径（不含 user_id / chat_id）。
- ``sanitize_model_output(model_output)``：丢弃模型输出里的 ``org_id`` 并记 ``INV-2005``。
- ``collect_ticket_redeem_issues(...)`` / ``validate_ticket_set(tickets)``：点选凭证兑换与出票唯一性。

每条 ``Issue`` 带 JSON Pointer、中文说明、规则 ID、文档章节，文档已定义错误码时带 ``error_code``。
"""

from __future__ import annotations

import argparse
import copy
import datetime as _dt
import hashlib
import json
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from jsonschema import Draft202012Validator, FormatChecker

CONTRACTS_DIR = Path(__file__).resolve().parent

SCHEMA_FILES: dict[str, str] = {
    "session_event/1": "session_event.v1.schema.json",
    "invoice_task/1": "invoice_task.v1.schema.json",
    "auth_state/1": "auth_state.v1.schema.json",
    "config/1": "config.v1.schema.json",
    "org_select_ticket/1": "org_select_ticket.v1.schema.json",
}

DOC_REF: dict[str, str] = {
    "session_event/1": "§3.1",
    "invoice_task/1": "§3.2 / §3.2.1",
    "auth_state/1": "§3.3",
    "config/1": "§3.4",
    "org_select_ticket/1": "§3.7",
}

TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED_FINAL", "CANCELLED", "EXPIRED"})
HANGING_STATES = frozenset({"NEED_CLARIFY", "NEED_ORG", "WAIT_AUTH"})

# §3.2.1 迁移表；终态与 UNKNOWN 单独处理。
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "RECEIVED": frozenset({"PARSED", "NEED_CLARIFY", "CANCELLED"}),
    "NEED_CLARIFY": frozenset({"PARSED", "EXPIRED", "CANCELLED"}),
    "PARSED": frozenset({"QUOTED", "NEED_ORG", "CANCELLED"}),
    "NEED_ORG": frozenset({"PARSED", "EXPIRED", "CANCELLED"}),
    "QUOTED": frozenset({"DRAFTED", "CANCELLED"}),
    "DRAFTED": frozenset({"AWAIT_CONFIRM", "CANCELLED"}),
    "AWAIT_CONFIRM": frozenset({"SUBMITTING", "EXPIRED", "WAIT_AUTH", "CANCELLED"}),
    "WAIT_AUTH": frozenset({"SUBMITTING", "CANCELLED", "FAILED_FINAL"}),
    "SUBMITTING": frozenset({"SUCCEEDED", "FAILED_RETRYABLE", "UNKNOWN"}),
    "FAILED_RETRYABLE": frozenset({"SUBMITTING", "FAILED_FINAL"}),
    "UNKNOWN": frozenset({"SUCCEEDED", "FAILED_FINAL"}),
}

ORG_REQUIRED_STATES = frozenset(
    {
        "PARSED",
        "QUOTED",
        "DRAFTED",
        "AWAIT_CONFIRM",
        "WAIT_AUTH",
        "SUBMITTING",
        "FAILED_RETRYABLE",
        "UNKNOWN",
        "SUCCEEDED",
        "FAILED_FINAL",
    }
)

QUOTE_REQUIRED_STATES = frozenset(
    {
        "QUOTED",
        "DRAFTED",
        "AWAIT_CONFIRM",
        "WAIT_AUTH",
        "SUBMITTING",
        "FAILED_RETRYABLE",
        "UNKNOWN",
        "SUCCEEDED",
        "FAILED_FINAL",
    }
)

# §2.2 验收 10：终态后允许写的列（封闭列表）
TERMINAL_WRITABLE_FIELDS = frozenset(
    {
        "lifecycle",
        "lifecycle_history",
        "reconcile",
        "pdf_path",
        "ofd_path",
        "xml_path",
        "pdf_sha256",
        "invoice_no",
        "invoice_date",
        "tax_bureau_code",
        "tax_bureau_msg",
        "tax_bureau_msg_sha256",
        "archive_state",
        "updated_at",
    }
)

# §3.0 敏感 + §3.3 契约级禁令：这些字段名一律不得出现在契约里。
FORBIDDEN_FIELD_NAMES = frozenset(
    {
        "cookie",
        "cookies",
        "password",
        "passwd",
        "secret",
        "api_key",
        "access_token",
        "refresh_token",
        "code",
        "sms_code",
        "verify_code",
        "verification_code",
    }
)

PROBE_RESULT_ENUM = frozenset(
    {"ok", "login_required", "risk_blocked", "network_error", "unknown"}
)

TICKET_TTL_SECONDS = 300  # §3.7 TTL 5 分钟

MODEL_ORG_ID_ERROR_CODE = "INV-2005"
CROSS_TENANT_ORG_ERROR_CODE = "INV-2004"
TICKET_INVALID_ERROR_CODE = "INV-2003"

_MONEY_KEYWORDS = {
    "amount_total",
    "tax_total",
    "amount_with_tax",
    "amount",
    "tax_amount",
    "unit_price",
}


class Issue:
    """一条校验问题。``pointer`` 为 JSON Pointer，根节点用 ``""`` 表示。"""

    __slots__ = ("rule", "pointer", "message", "doc_ref", "error_code")

    def __init__(
        self,
        rule: str,
        pointer: str,
        message: str,
        doc_ref: str,
        error_code: str | None = None,
    ) -> None:
        self.rule = rule
        self.pointer = pointer
        self.message = message
        self.doc_ref = doc_ref
        self.error_code = error_code

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "rule": self.rule,
            "pointer": self.pointer,
            "message": self.message,
            "doc_ref": self.doc_ref,
        }
        if self.error_code:
            data["error_code"] = self.error_code
        return data

    def __str__(self) -> str:
        location = self.pointer or "/"
        code = f" [{self.error_code}]" if self.error_code else ""
        return f"{location} [{self.rule}]{code} {self.message}"

    def __repr__(self) -> str:  # pragma: no cover - 便于调试
        return f"Issue({self.rule!r}, {self.pointer!r})"


class ContractValidationError(Exception):
    """契约校验失败；``issues`` 内每条都带 JSON Pointer 与中文说明。"""

    def __init__(self, issues: Sequence[Issue], schema_version: str | None = None) -> None:
        self.issues = tuple(issues)
        self.schema_version = schema_version
        message = self._render()
        super().__init__(message)

    def _render(self) -> str:
        head = "契约校验失败" if not self.schema_version else f"契约校验失败（{self.schema_version}）"
        lines = [f"{head}，共 {len(self.issues)} 条问题："]
        lines.extend(f"- {issue}" for issue in self.issues)
        return "\n".join(lines)

    @property
    def error_codes(self) -> tuple[str, ...]:
        return tuple(i.error_code for i in self.issues if i.error_code)


# ---------------------------------------------------------------------------
# Schema 装载
# ---------------------------------------------------------------------------


@lru_cache(maxsize=len(SCHEMA_FILES))
def load_schema(schema_version: str) -> dict[str, Any]:
    """按 ``schema_version`` 读取并缓存 JSON Schema。"""
    if schema_version not in SCHEMA_FILES:
        raise KeyError(f"未登记的契约版本：{schema_version}")
    path = CONTRACTS_DIR / SCHEMA_FILES[schema_version]
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def supported_versions() -> tuple[str, ...]:
    return tuple(SCHEMA_FILES)


_FORMAT_CHECKER = FormatChecker()


@_FORMAT_CHECKER.checks("date-time", raises=(ValueError, TypeError))
def _check_iso8601_with_tz(value: Any) -> bool:
    """§3.0：时间必须是带时区的 ISO-8601。"""
    if not isinstance(value, str):
        return True  # 类型错误由 type 关键字负责
    parsed = _parse_timestamp(value)
    return parsed is not None


def _parse_timestamp(value: Any) -> _dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


# ---------------------------------------------------------------------------
# JSON Pointer 与 jsonschema 报错翻译
# ---------------------------------------------------------------------------


def build_pointer(parts: Iterable[Any]) -> str:
    return "".join(
        "/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts
    )


_TYPE_NAMES = {
    "object": "对象",
    "array": "数组",
    "string": "字符串",
    "integer": "整数",
    "number": "数字",
    "boolean": "布尔值",
    "null": "null",
}


def _format_types(expected: Any) -> str:
    if isinstance(expected, list):
        return " 或 ".join(_TYPE_NAMES.get(str(item), str(item)) for item in expected)
    return _TYPE_NAMES.get(str(expected), str(expected))


def _format_allowed(values: Sequence[Any], limit: int = 12) -> str:
    rendered = [json.dumps(v, ensure_ascii=False) for v in values[:limit]]
    if len(values) > limit:
        rendered.append("…")
    return " / ".join(rendered)


def _jsonschema_issue(error: Any, doc_ref: str) -> Issue:
    path = list(error.absolute_path)
    keyword = error.validator
    expected = error.validator_value

    if keyword == "required":
        instance = error.instance if isinstance(error.instance, Mapping) else {}
        missing = [name for name in expected if name not in instance]
        missing = missing or ["<未知>"]
        return Issue(
            "SCHEMA_REQUIRED",
            build_pointer(path + [missing[0]]),
            f"缺少必填字段：{'、'.join(missing)}",
            doc_ref,
        )

    if keyword == "type":
        return Issue(
            "SCHEMA_TYPE",
            build_pointer(path),
            f"字段类型错误：应为 {_format_types(expected)}",
            doc_ref,
        )

    if keyword == "enum":
        return Issue(
            "SCHEMA_ENUM",
            build_pointer(path),
            f"取值不在允许枚举内，允许值：{_format_allowed(list(expected))}",
            doc_ref,
        )

    if keyword == "const":
        return Issue(
            "SCHEMA_CONST",
            build_pointer(path),
            f"取值必须恒为 {json.dumps(expected, ensure_ascii=False)}",
            doc_ref,
        )

    if keyword == "pattern":
        return Issue(
            "SCHEMA_PATTERN",
            build_pointer(path),
            f"字符串不符合约定格式（pattern：{expected}）",
            doc_ref,
        )

    if keyword == "format":
        return Issue(
            "SCHEMA_FORMAT",
            build_pointer(path),
            "格式不合法：时间必须是带时区的 ISO-8601（§3.0）",
            doc_ref,
        )

    if keyword == "maxItems":
        actual = len(error.instance) if isinstance(error.instance, Sequence) else "?"
        return Issue(
            "SCHEMA_MAX_ITEMS",
            build_pointer(path),
            f"数组元素数量 {actual} 超过上限 {expected}",
            doc_ref,
        )

    if keyword == "minItems":
        actual = len(error.instance) if isinstance(error.instance, Sequence) else "?"
        return Issue(
            "SCHEMA_MIN_ITEMS",
            build_pointer(path),
            f"数组元素数量 {actual} 少于下限 {expected}",
            doc_ref,
        )

    if keyword == "minLength":
        actual = len(error.instance) if isinstance(error.instance, str) else "?"
        return Issue(
            "SCHEMA_MIN_LENGTH",
            build_pointer(path),
            f"字符串长度 {actual} 少于下限 {expected}",
            doc_ref,
        )

    if keyword == "maxLength":
        return Issue(
            "SCHEMA_MAX_LENGTH",
            build_pointer(path),
            f"字符串长度超过上限 {expected}",
            doc_ref,
        )

    if keyword == "additionalProperties":
        text = error.message
        extras = re.findall(r"'([^']+)' was unexpected", text)
        extra = extras[0] if extras else "<未知>"
        return Issue(
            "SCHEMA_ADDITIONAL_PROPERTY",
            build_pointer(path + [extra]),
            f"该对象不允许出现字段：{'、'.join(extras) or extra}",
            doc_ref,
        )

    if keyword in {"anyOf", "oneOf"}:
        return Issue(
            "SCHEMA_STRUCTURE",
            build_pointer(path),
            "结构不符合任何允许的形式",
            doc_ref,
        )

    if keyword in {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}:
        return Issue(
            "SCHEMA_RANGE",
            build_pointer(path),
            f"数值超出允许范围（{keyword}：{expected}）",
            doc_ref,
        )

    if keyword == "uniqueItems":
        return Issue(
            "SCHEMA_UNIQUE_ITEMS",
            build_pointer(path),
            "数组元素不得重复",
            doc_ref,
        )

    if keyword == "if":
        return Issue(
            "SCHEMA_CONDITION",
            build_pointer(path),
            "条件约束未满足",
            doc_ref,
        )

    return Issue(
        "SCHEMA_OTHER",
        build_pointer(path),
        f"不符合 schema 约束（{keyword}）",
        doc_ref,
    )


# ---------------------------------------------------------------------------
# 语义规则
# ---------------------------------------------------------------------------


def _issue(
    rule: str,
    pointer: str,
    message: str,
    doc_ref: str,
    error_code: str | None = None,
) -> Issue:
    return Issue(rule, pointer, message, doc_ref, error_code)


def _iter_forbidden_fields(node: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], str]]:
    if isinstance(node, Mapping):
        for key, value in node.items():
            if key in FORBIDDEN_FIELD_NAMES:
                yield path + (key,), key
            yield from _iter_forbidden_fields(value, path + (key,))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _iter_forbidden_fields(value, path + (index,))


def _forbidden_field_issues(payload: Any, version: str) -> list[Issue]:
    issues: list[Issue] = []
    for path, name in _iter_forbidden_fields(payload):
        issues.append(
            _issue(
                "FORBIDDEN_SECRET_FIELD",
                build_pointer(path),
                f"契约内不得出现明文凭据 / cookie / 验证码字段「{name}」（§3.0 敏感约定、§3.3 契约级禁令）",
                DOC_REF.get(version, "§3.0"),
            )
        )
    return issues


def _money_cent_issues(payload: Mapping[str, Any], version: str) -> list[Issue]:
    """金额必须是整数分：JSON 的 ``1000.0`` 会被 schema 当整数，这里按 Python 类型挡住浮点元。"""
    issues: list[Issue] = []

    def check(path: tuple[Any, ...], value: Any) -> None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return
        if not isinstance(value, int):
            issues.append(
                _issue(
                    "AMOUNT_MUST_BE_CENT",
                    build_pointer(path),
                    "金额必须用「分」的整数表示（禁止浮点元），例如 1000 元应写 100000",
                    DOC_REF.get(version, "§3.0"),
                )
            )

    if version == "invoice_task/1":
        for name in ("amount_total", "tax_total", "amount_with_tax"):
            if name in payload:
                check((name,), payload[name])
        items = payload.get("items")
        if isinstance(items, list):
            for index, item in enumerate(items):
                if not isinstance(item, Mapping):
                    continue
                for name in ("unit_price", "amount", "tax_amount"):
                    if name in item:
                        check(("items", index, name), item[name])
    elif version == "config/1":
        invoice = payload.get("invoice")
        if isinstance(invoice, Mapping):
            for name in ("max_amount_per_invoice", "daily_limit"):
                if name in invoice:
                    check(("invoice", name), invoice[name])
    elif version == "org_select_ticket/1":
        digest = payload.get("task_digest")
        if isinstance(digest, Mapping) and "amount_with_tax" in digest:
            check(("task_digest", "amount_with_tax"), digest["amount_with_tax"])

    return issues


def _reconcile_issue(task: Mapping[str, Any], pointer: str = "/reconcile") -> Issue | None:
    reconcile = task.get("reconcile")
    if not isinstance(reconcile, Mapping):
        return _issue(
            "UNKNOWN_RECONCILE_REQUIRED",
            pointer,
            "UNKNOWN 只能经人工对账落定，必须写 reconcile{by, at, evidence}（§3.2.1）",
            "§3.2.1",
        )
    missing = [key for key in ("by", "at", "evidence") if not reconcile.get(key)]
    if missing:
        return _issue(
            "UNKNOWN_RECONCILE_REQUIRED",
            build_pointer(["reconcile", missing[0]]),
            f"UNKNOWN 人工对账落定缺少 { '、'.join(missing) }（§3.2.1：必填 reconcile{{by, at, evidence}}）",
            "§3.2.1",
        )
    return None


def _transition_issues(
    prev_state: str,
    next_state: str,
    task: Mapping[str, Any] | None,
    pointer: str,
) -> list[Issue]:
    """§3.2.1 状态机单次迁移校验。"""
    issues: list[Issue] = []

    if prev_state == next_state:
        return issues

    if prev_state in TERMINAL_STATES:
        return [
            _issue(
                "TERMINAL_TRANSITION",
                pointer,
                f"终态之间不可互转：{prev_state} → {next_state}（§3.2.1）",
                "§3.2.1",
            )
        ]

    if prev_state == "UNKNOWN":
        if next_state in {"SUCCEEDED", "FAILED_FINAL"}:
            assert task is not None
            issue = _reconcile_issue(task)
            if issue is not None:
                issues.append(issue)
            return issues
        issues.append(
            _issue(
                "UNKNOWN_MANUAL_ONLY",
                pointer,
                f"UNKNOWN 是「未落定」而非终态：禁止自动重试 / 自动关闭，只能人工对账落定（不得转 {next_state}）",
                "§3.2.1",
            )
        )
        return issues

    allowed = ALLOWED_TRANSITIONS.get(prev_state)
    if allowed is None:
        issues.append(
            _issue(
                "UNKNOWN_STATE",
                pointer,
                f"未知状态：{prev_state}",
                "§3.2.1",
            )
        )
        return issues

    if next_state not in allowed:
        issues.append(
            _issue(
                "INVALID_TRANSITION",
                pointer,
                f"不允许的状态迁移：{prev_state} → {next_state}（允许：{'、'.join(sorted(allowed)) or '无'}）",
                "§3.2.1",
            )
        )
    return issues


def _history_issues(task: Mapping[str, Any]) -> list[Issue]:
    issues: list[Issue] = []
    history = task.get("state_history")
    if not isinstance(history, list) or not history:
        return issues

    for index in range(1, len(history)):
        prev_entry, next_entry = history[index - 1], history[index]
        if not isinstance(prev_entry, Mapping) or not isinstance(next_entry, Mapping):
            continue
        prev_state = prev_entry.get("state")
        next_state = next_entry.get("state")
        if not isinstance(prev_state, str) or not isinstance(next_state, str):
            continue
        issues.extend(
            _transition_issues(
                prev_state,
                next_state,
                task,
                build_pointer(["state_history", index, "state"]),
            )
        )

    last = history[-1]
    if isinstance(last, Mapping):
        last_state = last.get("state")
        current = task.get("state")
        if isinstance(last_state, str) and isinstance(current, str) and last_state != current:
            issues.append(
                _issue(
                    "STATE_HISTORY_LAST_MISMATCH",
                    "/state",
                    f"当前 state={current} 与 state_history 末条 {last_state} 不一致",
                    "§3.2",
                )
            )
    return issues


def _invoice_state_issues(task: Mapping[str, Any]) -> list[Issue]:
    issues: list[Issue] = []
    state = task.get("state")
    if not isinstance(state, str):
        return issues

    terminal_at = task.get("terminal_at")
    if state in TERMINAL_STATES:
        if not isinstance(terminal_at, str) or not terminal_at.strip():
            issues.append(
                _issue(
                    "TERMINAL_AT_REQUIRED",
                    "/terminal_at",
                    f"终态 {state} 必须写 terminal_at",
                    "§3.2",
                )
            )
    elif terminal_at is not None:
        issues.append(
            _issue(
                "TERMINAL_AT_NOT_ALLOWED",
                "/terminal_at",
                f"非终态 {state} 不应写 terminal_at（应为 null）",
                "§3.2",
            )
        )

    org_id = task.get("org_id")
    if org_id is None:
        if state in ORG_REQUIRED_STATES:
            issues.append(
                _issue(
                    "ORG_REQUIRED",
                    "/org_id",
                    f"状态 {state} 已有主体绑定语义，org_id 不得为空（未绑定主体应停在 NEED_ORG，§3.2.1）",
                    "§3.2.1",
                )
            )
        if task.get("lock_key"):
            issues.append(
                _issue(
                    "LOCK_KEY_WITHOUT_ORG",
                    "/lock_key",
                    "主体未定时算不出 lock_key（lock_key 含 org_id），该状态不写 lock_key、不占锁",
                    "§3.2.1",
                )
            )

    if state in QUOTE_REQUIRED_STATES and not task.get("quote_id"):
        issues.append(
            _issue(
                "QUOTE_REQUIRED",
                "/quote_id",
                f"状态 {state} 已越过 QUOTED，quote_id 必填（强制试算，§3.2.1）",
                "§3.2",
            )
        )

    if state == "NEED_ORG":
        pending = task.get("org_pending")
        if not isinstance(pending, Mapping) or not pending.get("expire_at"):
            issues.append(
                _issue(
                    "NEED_ORG_PENDING_WINDOW",
                    "/org_pending/expire_at",
                    "NEED_ORG 必须带 org_pending.expire_at（默认 30 分钟），到期强制落 EXPIRED",
                    "§3.2.1",
                )
            )
        if org_id is not None:
            issues.append(
                _issue(
                    "NEED_ORG_ORG_BOUND",
                    "/org_id",
                    "NEED_ORG 表示主体未定，此时不应已有 org_id",
                    "§3.2.1",
                )
            )

    if state == "WAIT_AUTH":
        remote_file = task.get("remote_task_file")
        if isinstance(remote_file, str) and remote_file.strip():
            issues.append(
                _issue(
                    "WAIT_AUTH_AFTER_SUBMIT",
                    "/remote_task_file",
                    "WAIT_AUTH 只能在提交动作发起之前进入：remote_task_file 必须为空（已产生则只能进 UNKNOWN）",
                    "§3.2.1",
                )
            )
        suspend = task.get("suspend")
        if not isinstance(suspend, Mapping) or not suspend.get("resume_deadline"):
            issues.append(
                _issue(
                    "WAIT_AUTH_DEADLINE",
                    "/suspend/resume_deadline",
                    "WAIT_AUTH 必须带 suspend.resume_deadline，到期落 CANCELLED / FAILED_FINAL，不得永久挂起",
                    "§3.2.1",
                )
            )
        elif suspend.get("reason") not in (None, "WAIT_AUTH"):
            issues.append(
                _issue(
                    "WAIT_AUTH_SUSPEND_REASON",
                    "/suspend/reason",
                    "WAIT_AUTH 状态下 suspend.reason 应为 WAIT_AUTH",
                    "§3.2",
                )
            )

    return issues


def _org_catalog_issue(
    payload: Mapping[str, Any],
    org_catalog: Mapping[str, Sequence[str]] | None,
    pointer: str = "/org_id",
) -> list[Issue]:
    if not org_catalog:
        return []
    org_id = payload.get("org_id")
    tenant_id = payload.get("tenant_id")
    if not isinstance(org_id, str) or not isinstance(tenant_id, str):
        return []
    allowed = org_catalog.get(tenant_id)
    if allowed is None or org_id not in allowed:
        return [
            _issue(
                "CROSS_TENANT_ORG",
                pointer,
                f"主体 {org_id} 不在机构 {tenant_id} 的主体清单内（跨机构一律拒绝，不做就近匹配）",
                "§3.5",
                CROSS_TENANT_ORG_ERROR_CODE,
            )
        ]
    return []


def _session_event_issues(payload: Mapping[str, Any]) -> list[Issue]:
    issues: list[Issue] = []
    msg_type = payload.get("msg_type")
    if isinstance(msg_type, str) and msg_type != "text":
        issues.append(
            _issue(
                "SESSION_MSG_TYPE_REJECTED",
                "/msg_type",
                f"一期只接受 text，msg_type={msg_type} 一律拒收（不下载 media、不入档）",
                "§3.1",
            )
        )
    chat_type = payload.get("chat_type")
    if isinstance(chat_type, str) and chat_type != "group":
        issues.append(
            _issue(
                "SESSION_CHAT_TYPE_REJECTED",
                "/chat_type",
                f"一期只接受 group，chat_type={chat_type} 一律拒收",
                "§3.1",
            )
        )
    attachments = payload.get("attachments")
    if isinstance(attachments, list) and attachments:
        issues.append(
            _issue(
                "SESSION_ATTACHMENTS_NOT_EMPTY",
                "/attachments",
                "attachments 一期恒为空数组",
                "§3.1",
            )
        )
    return issues


def _auth_state_issues(payload: Mapping[str, Any]) -> list[Issue]:
    issues: list[Issue] = []
    probe = payload.get("last_probe_result")
    if isinstance(probe, str) and probe not in PROBE_RESULT_ENUM:
        if not payload.get("last_probe_result_sha256"):
            issues.append(
                _issue(
                    "AUTH_PROBE_RESULT_FREETEXT",
                    "/last_probe_result",
                    "探测结论优先用白名单枚举；出现自由文本时须按 §3.6 强制脱敏，脱敏失败只存 last_probe_result_sha256",
                    "§3.3",
                )
            )
    return issues


def _config_issues(payload: Mapping[str, Any]) -> list[Issue]:
    issues: list[Issue] = []
    alert = payload.get("ops", {}).get("alert") if isinstance(payload.get("ops"), Mapping) else None
    capacity = (
        payload.get("storage", {}).get("capacity")
        if isinstance(payload.get("storage"), Mapping)
        else None
    )
    if isinstance(alert, Mapping) and isinstance(capacity, Mapping):
        pairs = (
            ("disk_warn_pct", "disk_warn_pct"),
            ("disk_block_pct", "disk_min_free_pct"),
        )
        for alert_key, capacity_key in pairs:
            alert_value = alert.get(alert_key)
            capacity_value = capacity.get(capacity_key)
            if (
                isinstance(alert_value, int)
                and not isinstance(alert_value, bool)
                and isinstance(capacity_value, int)
                and not isinstance(capacity_value, bool)
                and alert_value != capacity_value
            ):
                issues.append(
                    _issue(
                        "CONFIG_ALERT_THRESHOLD_MISMATCH",
                        build_pointer(["ops", "alert", alert_key]),
                        f"ops.alert.{alert_key}={alert_value} 与 storage.capacity.{capacity_key}={capacity_value} 必须同值（两处必须一致）",
                        "§3.4",
                    )
                )
    return issues


def _ticket_issues(payload: Mapping[str, Any]) -> list[Issue]:
    issues: list[Issue] = []

    issued_at = _parse_timestamp(payload.get("issued_at"))
    expire_at = _parse_timestamp(payload.get("expire_at"))
    if issued_at and expire_at:
        ttl = (expire_at - issued_at).total_seconds()
        if ttl <= 0 or ttl > TICKET_TTL_SECONDS:
            issues.append(
                _issue(
                    "TICKET_TTL",
                    "/expire_at",
                    f"点选凭证 TTL 为 5 分钟（300 秒），实际 {ttl:g} 秒",
                    "§3.7",
                )
            )

    task_ref = payload.get("task_ref")
    digest = payload.get("task_digest")
    if isinstance(task_ref, str) and isinstance(digest, Mapping):
        tail = digest.get("task_ref_tail6")
        if isinstance(tail, str) and tail != task_ref[-6:]:
            issues.append(
                _issue(
                    "TICKET_DIGEST_MISMATCH",
                    "/task_digest/task_ref_tail6",
                    f"卡片摘要的 task_ref 末 6 位（{tail}）与 task_ref 实际末 6 位（{task_ref[-6:]}）不一致",
                    "§3.7",
                )
            )

    state = payload.get("state")
    redeemed_at = payload.get("redeemed_at")
    redeemed_by = payload.get("redeemed_by")
    if state == "redeemed":
        missing = [name for name in ("redeemed_at", "redeemed_by") if not payload.get(name)]
        if missing:
            issues.append(
                _issue(
                    "TICKET_REDEEMED_FIELDS",
                    build_pointer([missing[0]]),
                    f"state=redeemed 必须写 {'、'.join(missing)}",
                    "§3.7",
                )
            )
    elif state == "issued":
        present = [name for name in ("redeemed_at", "redeemed_by") if payload.get(name)]
        if present:
            issues.append(
                _issue(
                    "TICKET_ISSUED_DIRTY",
                    build_pointer([present[0]]),
                    f"state=issued 时不应已有 {'、'.join(present)}",
                    "§3.7",
                )
            )

    user_id = payload.get("user_id")
    redeem_mode = payload.get("redeem_mode")
    proxy_reason = payload.get("proxy_reason")
    if isinstance(redeemed_by, str) and isinstance(user_id, str) and redeemed_by != user_id:
        if redeem_mode != "proxy":
            issues.append(
                _issue(
                    "TICKET_PROXY_MODE_REQUIRED",
                    "/redeem_mode",
                    "redeemed_by 与 user_id 不等时必须标 redeem_mode=proxy（台账标「代点」）",
                    "§3.7",
                )
            )
        if not proxy_reason:
            issues.append(
                _issue(
                    "TICKET_PROXY_REASON_REQUIRED",
                    "/proxy_reason",
                    "代点必须填 proxy_reason",
                    "§3.7",
                )
            )
    if redeem_mode == "proxy" and not proxy_reason:
        issues.append(
            _issue(
                "TICKET_PROXY_REASON_REQUIRED",
                "/proxy_reason",
                "redeem_mode=proxy 时 proxy_reason 必填",
                "§3.7",
            )
        )
    if redeem_mode == "self" and isinstance(redeemed_by, str) and isinstance(user_id, str) and redeemed_by != user_id:
        issues.append(
            _issue(
                "TICKET_SELF_MODE_CONFLICT",
                "/redeem_mode",
                "redeemed_by 与 user_id 不等，不能标 redeem_mode=self",
                "§3.7",
            )
        )

    return issues


def _ticket_org_issue(
    payload: Mapping[str, Any],
    org_catalog: Mapping[str, Sequence[str]] | None,
) -> list[Issue]:
    if not org_catalog:
        return []
    org_id = payload.get("org_id")
    tenant_id = payload.get("tenant_id")
    if not isinstance(org_id, str) or not isinstance(tenant_id, str):
        return []
    allowed = org_catalog.get(tenant_id)
    if allowed is None or org_id not in allowed:
        return [
            _issue(
                "CROSS_TENANT_ORG",
                "/org_id",
                f"主体 {org_id} 不属于机构 {tenant_id}，点选一律拒绝（跨机构不做就近匹配）",
                "§3.5",
                CROSS_TENANT_ORG_ERROR_CODE,
            )
        ]
    return []


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------


def collect_issues(
    payload: Any,
    *,
    org_catalog: Mapping[str, Sequence[str]] | None = None,
    previous: Mapping[str, Any] | None = None,
    sibling_tickets: Sequence[Mapping[str, Any]] | None = None,
) -> list[Issue]:
    """收集全部校验问题（不抛异常）。

    ``org_catalog``：``{tenant_id: [org_id, ...]}``，提供时校验跨机构（``INV-2004``）。
    ``previous``：上一版任务快照，提供时追加 ``org_id`` 不可变与终态列级校验。
    ``sibling_tickets``：同一 ``task_ref`` 的其它 ticket，提供时校验「同时只允许一张 issued」。
    """
    issues: list[Issue] = []

    if not isinstance(payload, Mapping):
        return [
            _issue(
                "PAYLOAD_NOT_OBJECT",
                "",
                "契约根节点必须是 JSON 对象",
                "§3.0",
            )
        ]

    schema_version = payload.get("schema_version")
    if not isinstance(schema_version, str) or not schema_version:
        return [
            _issue(
                "SCHEMA_VERSION_MISSING",
                "/schema_version",
                "缺少 schema_version，无法分派契约",
                "§3.0",
            )
        ]

    if schema_version not in SCHEMA_FILES:
        return [
            _issue(
                "SCHEMA_VERSION_UNKNOWN",
                "/schema_version",
                f"未知契约版本 {schema_version}，已登记：{'、'.join(SCHEMA_FILES)}",
                "§3.0",
            )
        ]

    doc_ref = DOC_REF[schema_version]
    schema = load_schema(schema_version)
    validator = Draft202012Validator(schema, format_checker=_FORMAT_CHECKER)
    schema_errors = sorted(validator.iter_errors(payload), key=lambda err: list(err.absolute_path))
    for error in schema_errors:
        issues.append(_jsonschema_issue(error, doc_ref))

    issues.extend(_forbidden_field_issues(payload, schema_version))
    issues.extend(_money_cent_issues(payload, schema_version))

    if schema_version == "session_event/1":
        issues.extend(_session_event_issues(payload))
    elif schema_version == "invoice_task/1":
        issues.extend(_history_issues(payload))
        issues.extend(_invoice_state_issues(payload))
        issues.extend(_org_catalog_issue(payload, org_catalog))
        if previous is not None:
            issues.extend(collect_task_update_issues(previous, payload))
    elif schema_version == "auth_state/1":
        issues.extend(_auth_state_issues(payload))
    elif schema_version == "config/1":
        issues.extend(_config_issues(payload))
    elif schema_version == "org_select_ticket/1":
        issues.extend(_ticket_issues(payload))
        issues.extend(_ticket_org_issue(payload, org_catalog))
        if sibling_tickets:
            issues.extend(collect_ticket_set_issues([payload, *sibling_tickets]))

    return _dedupe(issues)


def validate(
    payload: Any,
    *,
    org_catalog: Mapping[str, Sequence[str]] | None = None,
    previous: Mapping[str, Any] | None = None,
    sibling_tickets: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    """按 ``schema_version`` 分派校验；有问题抛 ``ContractValidationError``。"""
    issues = collect_issues(
        payload,
        org_catalog=org_catalog,
        previous=previous,
        sibling_tickets=sibling_tickets,
    )
    if issues:
        version = payload.get("schema_version") if isinstance(payload, Mapping) else None
        raise ContractValidationError(issues, version if isinstance(version, str) else None)


def validate_schema_only(payload: Any) -> None:
    """只跑 JSON Schema（不跑语义规则），用于区分结构错误与业务约束错误。"""
    if not isinstance(payload, Mapping):
        raise ContractValidationError(
            [_issue("PAYLOAD_NOT_OBJECT", "", "契约根节点必须是 JSON 对象", "§3.0")]
        )
    version = payload.get("schema_version")
    if version not in SCHEMA_FILES:
        raise ContractValidationError(
            [
                _issue(
                    "SCHEMA_VERSION_UNKNOWN",
                    "/schema_version",
                    f"未知契约版本 {version}",
                    "§3.0",
                )
            ]
        )
    validator = Draft202012Validator(load_schema(version), format_checker=_FORMAT_CHECKER)
    issues = [_jsonschema_issue(err, DOC_REF[version]) for err in validator.iter_errors(payload)]
    if issues:
        raise ContractValidationError(issues, version)


def _dedupe(issues: Iterable[Issue]) -> list[Issue]:
    seen: set[tuple[str, str, str]] = set()
    result: list[Issue] = []
    for issue in issues:
        key = (issue.rule, issue.pointer, issue.message)
        if key in seen:
            continue
        seen.add(key)
        result.append(issue)
    return result


# ---------------------------------------------------------------------------
# 状态机 / 不可变性
# ---------------------------------------------------------------------------


def validate_task_transition(
    prev_state: str,
    next_state: str,
    task: Mapping[str, Any] | None = None,
) -> None:
    """校验一次状态迁移；``UNKNOWN → 终态`` 时 ``task`` 必须带 ``reconcile``。"""
    issues = _transition_issues(prev_state, next_state, task, "/state")
    if issues:
        raise ContractValidationError(issues, "invoice_task/1")


def collect_task_update_issues(
    previous: Mapping[str, Any],
    updated: Mapping[str, Any],
) -> list[Issue]:
    """任务更新校验：``org_id`` 写入即不可变、终态之间不可互转、终态列级可写性。"""
    issues: list[Issue] = []

    for field_name in ("org_id", "org_bound_at", "org_source"):
        before = previous.get(field_name)
        after = updated.get(field_name)
        if before not in (None, "") and after != before:
            issues.append(
                _issue(
                    "ORG_IMMUTABLE",
                    build_pointer([field_name]),
                    f"{field_name} 写入即不可变（{before!r} → {after!r}）；换主体只能整单作废重开",
                    "§3.2.1",
                )
            )

    prev_state = previous.get("state")
    next_state = updated.get("state")
    if isinstance(prev_state, str) and isinstance(next_state, str):
        if prev_state != next_state:
            issues.extend(_transition_issues(prev_state, next_state, updated, "/state"))
        if prev_state in TERMINAL_STATES:
            for key in updated:
                if key in ("state",) or key in TERMINAL_WRITABLE_FIELDS:
                    continue
                if updated.get(key) != previous.get(key):
                    issues.append(
                        _issue(
                            "TERMINAL_FIELD_LOCKED",
                            build_pointer([key]),
                            f"终态后不得改写 {key}；终态后允许写的列见 §2.2 验收 10 封闭列表",
                            "§2.2",
                        )
                    )
    return issues


def validate_task_update(previous: Mapping[str, Any], updated: Mapping[str, Any]) -> None:
    issues = collect_task_update_issues(previous, updated)
    if issues:
        raise ContractValidationError(issues, "invoice_task/1")


# ---------------------------------------------------------------------------
# 点选凭证：兑换、出票唯一性
# ---------------------------------------------------------------------------


def collect_ticket_redeem_issues(
    ticket: Mapping[str, Any],
    *,
    user_id: str,
    org_id: str,
    tenant_id: str | None = None,
    task: Mapping[str, Any] | None = None,
    now: _dt.datetime | None = None,
) -> list[Issue]:
    """兑换校验；不满足时回 ``INV-2003``（跨机构 ``INV-2004``）。"""
    issues: list[Issue] = []

    state = ticket.get("state")
    if state != "issued":
        issues.append(
            _issue(
                "TICKET_NOT_ISSUED",
                "/state",
                f"凭证状态为 {state}，不可兑换（一次性，issued → redeemed 必须原子）",
                "§3.7",
                TICKET_INVALID_ERROR_CODE,
            )
        )

    expire_at = _parse_timestamp(ticket.get("expire_at"))
    reference = now or _dt.datetime.now(_dt.timezone.utc)
    if expire_at and expire_at <= reference:
        issues.append(
            _issue(
                "TICKET_EXPIRED",
                "/expire_at",
                "凭证已过期，兑换一律拒绝",
                "§3.7",
                TICKET_INVALID_ERROR_CODE,
            )
        )

    ticket_user = ticket.get("user_id")
    if isinstance(ticket_user, str) and ticket_user != user_id:
        if ticket.get("redeem_mode") != "proxy" or not ticket.get("proxy_reason"):
            issues.append(
                _issue(
                    "TICKET_USER_MISMATCH",
                    "/user_id",
                    "兑换人与凭证发起人不一致，且未按代点留痕（redeem_mode=proxy + proxy_reason）",
                    "§3.7",
                    TICKET_INVALID_ERROR_CODE,
                )
            )

    if isinstance(ticket.get("org_id"), str) and ticket.get("org_id") != org_id:
        issues.append(
            _issue(
                "TICKET_ORG_MISMATCH",
                "/org_id",
                "兑换主体与凭证绑定的 org_id 不一致",
                "§3.7",
                TICKET_INVALID_ERROR_CODE,
            )
        )

    if tenant_id is not None and ticket.get("tenant_id") != tenant_id:
        issues.append(
            _issue(
                "TICKET_TENANT_MISMATCH",
                "/tenant_id",
                "凭证所属机构与兑换请求不一致（跨机构）",
                "§3.5",
                CROSS_TENANT_ORG_ERROR_CODE,
            )
        )

    if task is not None and task.get("org_id") not in (None, ""):
        issues.append(
            _issue(
                "TASK_ORG_ALREADY_BOUND",
                "/org_id",
                "任务主体已绑定，任何 ticket 兑换一律拒绝，且不得新增 lock_key",
                "§3.7",
                TICKET_INVALID_ERROR_CODE,
            )
        )

    return issues


def validate_ticket_redeem(
    ticket: Mapping[str, Any],
    *,
    user_id: str,
    org_id: str,
    tenant_id: str | None = None,
    task: Mapping[str, Any] | None = None,
    now: _dt.datetime | None = None,
) -> None:
    issues = collect_ticket_redeem_issues(
        ticket,
        user_id=user_id,
        org_id=org_id,
        tenant_id=tenant_id,
        task=task,
        now=now,
    )
    if issues:
        raise ContractValidationError(issues, "org_select_ticket/1")


def collect_ticket_set_issues(tickets: Sequence[Mapping[str, Any]]) -> list[Issue]:
    """同一 ``task_ref`` 同时只允许一张 issued；已 redeemed 后不再出票。"""
    issues: list[Issue] = []
    by_ref: dict[str, list[Mapping[str, Any]]] = {}
    for index, ticket in enumerate(tickets):
        if not isinstance(ticket, Mapping):
            continue
        task_ref = ticket.get("task_ref")
        if isinstance(task_ref, str):
            by_ref.setdefault(task_ref, []).append(ticket)

    for task_ref, group in by_ref.items():
        issued = [t for t in group if t.get("state") == "issued"]
        redeemed = [t for t in group if t.get("state") == "redeemed"]
        if len(issued) > 1:
            issues.append(
                _issue(
                    "TICKET_SINGLE_ISSUED",
                    "/state",
                    f"task_ref={task_ref} 同时存在 {len(issued)} 张 issued 凭证；重出票须把旧票置 revoked",
                    "§3.7",
                )
            )
        if issued and redeemed:
            issues.append(
                _issue(
                    "TICKET_REISSUE_AFTER_REDEEM",
                    "/state",
                    f"task_ref={task_ref} 已存在 redeemed 凭证，不得再出票",
                    "§3.7",
                )
            )
    return issues


def validate_ticket_set(tickets: Sequence[Mapping[str, Any]]) -> None:
    issues = collect_ticket_set_issues(tickets)
    if issues:
        raise ContractValidationError(issues, "org_select_ticket/1")


# ---------------------------------------------------------------------------
# 锁键口径（不含 user_id / chat_id）
# ---------------------------------------------------------------------------


def normalize_buyer_tax_no(value: str) -> str:
    """§3.2.1：去首尾空白 → 全角转半角 → 转大写 → 删空格与常见分隔符。"""
    if not isinstance(value, str):
        raise TypeError("buyer_tax_no 必须是字符串")
    text = unicodedata.normalize("NFKC", value.strip()).upper()
    return re.sub(r"[\s\-·—–_/]+", "", text)


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数（分），禁止浮点元：{value!r}")
    return value


def _canonical_quantity(value: Any) -> str:
    if isinstance(value, bool):
        raise ValueError("qty 不得为布尔值")
    if isinstance(value, (int, float)):
        return format(value, ".10g")
    return str(value)


def compute_items_digest(items: Sequence[Mapping[str, Any]]) -> str:
    """每行取 name + spec + unit + qty + unit_price(分) + tax_rate；按 name/spec/unit 字典序排序后整体 sha256。"""
    rows: list[tuple[str, str, str, str]] = []
    for item in items:
        name = str(item.get("name", ""))
        spec = str(item.get("spec", ""))
        unit = str(item.get("unit", ""))
        unit_price = _require_int(item.get("unit_price"), "items.unit_price")
        qty = _canonical_quantity(item.get("qty"))
        tax_rate = _canonical_quantity(item.get("tax_rate"))
        row = "|".join((name, spec, unit, qty, str(unit_price), tax_rate))
        rows.append((name, spec, unit, row))
    rows.sort(key=lambda entry: (entry[0], entry[1], entry[2], entry[3]))
    payload = "\n".join(entry[3] for entry in rows)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_instruction_fingerprint(
    *,
    buyer_tax_no: str,
    amount_cent: int,
    invoice_type: str,
    items: Sequence[Mapping[str, Any]],
) -> str:
    """指令指纹 = sha256(buyer_tax_no_norm + amount_cent + invoice_type + items_digest)。"""
    amount = _require_int(amount_cent, "amount_cent")
    if invoice_type not in ("数电普票", "数电专票"):
        raise ValueError(f"invoice_type 只能归一到「数电普票 / 数电专票」，收到：{invoice_type!r}")
    text = "|".join(
        (
            normalize_buyer_tax_no(buyer_tax_no),
            str(amount),
            invoice_type,
            compute_items_digest(items),
        )
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_lock_key(
    *,
    corpid: str,
    org_id: str | None,
    buyer_tax_no: str,
    amount_cent: int,
    invoice_type: str,
    items: Sequence[Mapping[str, Any]],
) -> str:
    """§3.2.1 锁键：sha256(corpid + org_id + 指令指纹)；签名不含 user_id / chat_id。

    主体未定（``org_id`` 为空）时算不出锁键，直接抛 ``ValueError``——对应 NEED_ORG 不占锁。
    """
    if not org_id:
        raise ValueError("主体未定时算不出 lock_key（lock_key 含 org_id），NEED_ORG 不得加锁")
    if not isinstance(corpid, str) or not corpid:
        raise ValueError("corpid 不得为空")
    fingerprint = compute_instruction_fingerprint(
        buyer_tax_no=buyer_tax_no,
        amount_cent=amount_cent,
        invoice_type=invoice_type,
        items=items,
    )
    return hashlib.sha256("|".join((corpid, org_id, fingerprint)).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 模型输出：org_id 一律丢弃并记 INV-2005
# ---------------------------------------------------------------------------


@dataclass
class SanitizedModelOutput:
    """模型输出净化结果。``value`` 可安全入槽位；``issues`` 记录被丢弃的 org_id（INV-2005）。"""

    value: dict[str, Any]
    dropped: tuple[str, ...] = ()
    issues: tuple[Issue, ...] = field(default_factory=tuple)

    @property
    def error_codes(self) -> tuple[str, ...]:
        return tuple(issue.error_code for issue in self.issues if issue.error_code)


def sanitize_model_output(model_output: Mapping[str, Any]) -> SanitizedModelOutput:
    """递归丢弃模型输出中的 ``org_id``（含嵌套），并生成 ``INV-2005`` 记录。

    模型输出里的 ``org_id`` 一律不采信；主体只能来自点选凭证兑换结果。
    """
    if not isinstance(model_output, Mapping):
        raise TypeError("模型输出必须是 JSON 对象")

    dropped: list[str] = []
    issues: list[Issue] = []

    def scrub(node: Any, path: tuple[Any, ...]) -> Any:
        if isinstance(node, Mapping):
            clean: dict[str, Any] = {}
            for key, value in node.items():
                child_path = path + (key,)
                if key == "org_id":
                    dropped.append(build_pointer(child_path))
                    issues.append(
                        _issue(
                            "MODEL_ORG_ID_DROPPED",
                            build_pointer(child_path),
                            "模型或文本携带的 org_id 一律丢弃，不得采信；主体只能来自点选凭证兑换（§3.2 D-13）",
                            "§3.2.1",
                            MODEL_ORG_ID_ERROR_CODE,
                        )
                    )
                    continue
                clean[key] = scrub(value, child_path)
            return clean
        if isinstance(node, list):
            return [scrub(item, path + (index,)) for index, item in enumerate(node)]
        return node

    value = scrub(model_output, ())
    return SanitizedModelOutput(value=value, dropped=tuple(dropped), issues=tuple(issues))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m contracts.validator",
        description="按 schema_version 校验 v3.0 契约文件（JSON Schema + 契约级语义规则）",
    )
    parser.add_argument("files", nargs="+", type=Path, help="待校验的 JSON 文件")
    parser.add_argument(
        "--org-catalog",
        type=Path,
        default=None,
        help="机构主体清单 JSON：{tenant_id: [org_id, ...]}，用于跨机构校验（INV-2004）",
    )
    args = parser.parse_args(argv)

    org_catalog = _load_json(args.org_catalog) if args.org_catalog else None
    failed = False
    for path in args.files:
        try:
            payload = _load_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            failed = True
            print(f"{path}: 读取失败：{exc}", file=sys.stderr)
            continue
        issues = collect_issues(payload, org_catalog=org_catalog)
        if issues:
            failed = True
            print(f"{path}: 校验失败，{len(issues)} 条问题")
            for issue in issues:
                print(f"  {issue}")
        else:
            print(f"{path}: 通过（{payload.get('schema_version')}）")
    return 1 if failed else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
