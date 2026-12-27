"""看板只读查询（任务看板 / 待办队列 / 台账 / 备份健康 / 审计）。

只读是**连接级**的：``sqlite3.connect("file:...?mode=ro")``，不跑迁移、不写开关、
不调用 ``startup_check``。看板进程因此可以和主业务进程同时开着，读不到数据时只影响自己。

时间一律走注入的 ``Clock``；停留时长由服务端算出（``age_seconds``），
前端每秒自行累加，避免浏览器与服务端时钟不一致。
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence
from urllib.parse import quote

from app.clock import Clock, iso, parse_iso
from app.domain.states import ALL_STATES
from app.errors import AppError
from app.orchestrator.money import yuan
from app.orchestrator.pipeline import mask_name
from app.storage.repo_alias import ChatAliasRepo
from app.storage.repo_health import HealthRepo
from app.storage.repo_last_message import ChatLastMessageRepo

# 看板必须显式包含的四类（即使为 0 也要出现在响应里）
REQUIRED_STATES: tuple[str, ...] = ("NEED_ORG", "WAIT_AUTH", "UNKNOWN", "FAILED_RETRYABLE")

STATE_LABELS: dict[str, str] = {
    "RECEIVED": "已接收",
    "PARSED": "已解析",
    "NEED_CLARIFY": "待补充",
    "NEED_ORG": "选主体",
    "QUOTED": "已试算",
    "DRAFTED": "已生成草稿",
    "AWAIT_CONFIRM": "待确认",
    "WAIT_AUTH": "等授权",
    "SUBMITTING": "提交中",
    "FAILED_RETRYABLE": "可重试失败",
    "UNKNOWN": "未落定",
    "SUCCEEDED": "已开票",
    "FAILED_FINAL": "最终失败",
    "CANCELLED": "已取消",
    "EXPIRED": "已过期",
}

TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED_FINAL", "CANCELLED", "EXPIRED"})
HANGING_STATES = frozenset({"NEED_CLARIFY", "NEED_ORG", "WAIT_AUTH"})

BOARD_TASK_LIMIT_PER_STATE = 50
BOARD_SCAN_LIMIT = 2000
LEDGER_DEFAULT_LIMIT = 50
AUDIT_DEFAULT_LIMIT = 100
MAX_LIMIT = 500

#: 「最近消息」列：正文最多展示 40 个字，超出截断并加省略号（按字符数，不按字节）。
LAST_MESSAGE_MAX_CHARS = 40
LAST_MESSAGE_EMPTY = "（暂无消息）"
#: 会话显示名允许从最近消息「推断」的最大长度（更长的内容只留在最近消息列）。
NAME_HINT_MAX_CHARS = 20
#: 非文本消息只显示类型名，不展示任何媒体内容。
MSG_TYPE_LABELS: dict[str, str] = {
    "image": "图片",
    "file": "文件",
    "voice": "语音",
    "video": "视频",
    "event": "事件",
    "mixed": "图文",
    "stream": "流式消息",
    "unsupported": "其他消息",
}

_TASK_COLUMNS = """
    t.task_id, t.state, t.buyer_name, t.buyer_tax_no, t.seller_name, t.org_id,
    t.invoice_type, t.amount_with_tax, t.created_at, t.updated_at, t.terminal_at,
    t.archive_state, t.org_pending_json, t.suspend_json, t.lock_key,
    t.invoice_no, t.pdf_path, t.ofd_path, t.xml_path, t.last_error_code,
    t.attempt, t.max_attempt,
    (SELECT MAX(st.at) FROM state_transition st
      WHERE st.task_id = t.task_id AND st.applied = 1) AS state_since
"""


def _ro_uri(path: Path) -> str:
    """SQLite 只读 URI（Windows 盘符与中文/空格路径都要能打开）。"""
    text = Path(path).resolve().as_posix()
    if not text.startswith("/"):
        text = "/" + text          # C:/... → /C:/...
    return f"file:{quote(text)}?mode=ro"


def _mask_tax_no(value: str | None) -> str:
    text = (value or "").strip()
    if len(text) < 8:
        return "*" * len(text)
    return f"{text[:4]}{'*' * (len(text) - 8)}{text[-4:]}"


def _loads(raw: Any) -> Any:
    if raw in (None, ""):
        return None
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None


def _last_message_preview(
    msg_type: Any, text: Any, truncated: bool | None = None
) -> dict[str, Any]:
    """「最近消息」列展示值：文本给正文（超 40 字截断），非文本给类型名。

    新表 ``chat_last_message`` 已经保存「打码 + 前 40 字」，并用 ``truncated``
    标记是否截断；回退到 ``msg_ledger`` 时（闲聊车道不存正文，D-17）这里自行判断。
    ``msg_type='text'`` 却没有正文时与「还没收到过可展示的消息」一样显示
    ``（暂无消息）``，不猜测内容。
    """
    kind = str(msg_type or "")
    if kind == "text":
        body = str(text or "").strip()
        if not body:
            return {"preview": LAST_MESSAGE_EMPTY, "is_text": False, "truncated": False}
        was_truncated = len(body) > LAST_MESSAGE_MAX_CHARS if truncated is None else bool(truncated)
        preview_body = body[:LAST_MESSAGE_MAX_CHARS]
        preview = preview_body + ("…" if was_truncated else "")
        return {"preview": preview, "is_text": True, "truncated": was_truncated}
    return {
        "preview": MSG_TYPE_LABELS.get(kind, "其他消息"),
        "is_text": False,
        "truncated": False,
    }


def _age_seconds(at: Any, now: datetime) -> int:
    """消息距现在多少秒；时间缺失或不合法时按 0 处理（前端只做相对展示）。"""
    try:
        return int(max((now - parse_iso(str(at))).total_seconds(), 0))
    except (TypeError, ValueError):
        return 0


def session_tail(identifier: str, width: int = 6) -> str:
    """会话标识的后 ``width`` 位（chat_id / user_id 都可能很长，只用于辨认）。"""
    text = str(identifier or "").strip()
    return text[-width:] if text else ""


def _name_hint(text: Any) -> str | None:
    """从最近消息里取一个「可能是单位名」的短文本，用作会话显示名提示。

    只接受单行、长度不超过 ``NAME_HINT_MAX_CHARS`` 的文本：长指令（如
    「帮我开一张…」）不当名字用。这里只是展示层猜测，不参与任何业务判定。
    """
    body = str(text or "").strip()
    if not body:
        return None
    line = body.splitlines()[0].strip()
    if not line or len(line) > NAME_HINT_MAX_CHARS:
        return None
    return line


def session_label(
    chat_type: str,
    *,
    alias: str | None = None,
    chat_name: str | None = None,
    user_name: str | None = None,
    session_key: str = "",
    last_message_text: str | None = None,
) -> dict[str, str]:
    """看板会话显示名：**别名 > 台账名称 > 最近消息推断 > 未命名 · 尾号**。

    真机回调没有群名/成员名（见 docs/S9-会话识别与别名.md），所以 ``chat_name`` /
    ``user_name`` 通常为空；这时用最近一条短消息当辨认提示（例如往群里发
    「昌邑德勤」认群），仍没有就落到「未命名群 / 单聊 · 尾号 XXXXXX」。
    小字完整 ID 由前端展示，服务端只负责给出可读名字。
    """
    alias_text = str(alias or "").strip()
    if alias_text:
        return {"name": alias_text, "name_source": "alias"}
    if chat_type == "group":
        label = str(chat_name or "").strip()
        if label:
            return {"name": label, "name_source": "chat_name"}
        hint = _name_hint(last_message_text)
        if hint:
            return {"name": hint, "name_source": "last_message"}
        return {
            "name": f"未命名群 · 尾号 {session_tail(session_key) or '——'}",
            "name_source": "fallback",
        }
    label = str(user_name or "").strip()
    if label:
        return {"name": label, "name_source": "user_name"}
    hint = _name_hint(last_message_text)
    if hint:
        return {"name": hint, "name_source": "last_message"}
    return {
        "name": f"未命名单聊 · 尾号 {session_tail(session_key) or '——'}",
        "name_source": "fallback",
    }
def _parse_bound(value: str, *, end: bool) -> str:
    """``since`` / ``until`` 参数：支持 ``YYYY-MM-DD`` 与带时区 ISO-8601。"""
    text = str(value or "").strip()
    if not text:
        raise AppError("CONSOLE_BAD_TIME", "时间参数为空", doc_ref="§2.10", exit_code=2)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        moment = datetime.fromisoformat(text).replace(tzinfo=timezone.utc)
        if end:
            moment = moment + timedelta(days=1) - timedelta(milliseconds=1)
        return iso(moment)
    try:
        return iso(parse_iso(text))
    except ValueError as exc:
        raise AppError(
            "CONSOLE_BAD_TIME",
            f"时间格式不合法：{text!r}（用 YYYY-MM-DD 或带时区 ISO-8601）",
            doc_ref="§2.10",
            exit_code=2,
        ) from exc


def _limit(value: str | int | None, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise AppError("CONSOLE_BAD_QUERY", f"limit 不是整数：{value!r}", doc_ref="§2.10", exit_code=2) from exc
    if number <= 0:
        raise AppError("CONSOLE_BAD_QUERY", "limit 必须为正整数", doc_ref="§2.10", exit_code=2)
    return min(number, MAX_LIMIT)


class ConsoleReader:
    def __init__(self, *, db_path: Path, archive_path: Path, tenant_id: str, settings: Any, clock: Clock) -> None:
        self.db_path = Path(db_path)
        self.archive_path = Path(archive_path)
        self.tenant_id = tenant_id
        self.settings = settings
        self.clock = clock
        self.health = HealthRepo()
        self.aliases = ChatAliasRepo()
        self.last_messages = ChatLastMessageRepo()

    # --- 连接 ---------------------------------------------------------------

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(_ro_uri(self.db_path), uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 3000")
            yield conn
        finally:
            conn.close()

    # --- 元信息 -------------------------------------------------------------

    def table_names(self) -> set[str]:
        with self._conn() as conn:
            return {
                str(row["name"])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }

    def table_columns(self, table: str) -> set[str]:
        """列名（含生成列）：``table_info`` 不返回 VIRTUAL 生成列，这里用 ``table_xinfo``。"""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(table or "")):
            raise ValueError(f"非法表名：{table!r}")
        with self._conn() as conn:
            return {
                str(row["name"])
                for row in conn.execute(f"PRAGMA table_xinfo({table})")
            }

    def meta(self) -> dict[str, Any]:
        return {
            "states": [
                {
                    "state": state,
                    "label": STATE_LABELS.get(state, state),
                    "terminal": state in TERMINAL_STATES,
                    "required": state in REQUIRED_STATES,
                    "hanging": state in HANGING_STATES,
                }
                for state in ALL_STATES
            ],
            "required_states": list(REQUIRED_STATES),
            "actions": [
                "resend_pdf",
                "regenerate_short_link",
                "reconcile_unknown",
                "backfill",
            ],
            "tenant_id": self.tenant_id,
        }

    # --- 会话绑定 -----------------------------------------------------------

    def chat_bindings(self) -> dict[str, Any]:
        """看板「会话绑定」页：系统见过的会话 + 当前绑定 + 可选主体清单。

        * 会话来自 ``msg_ledger``（群按 ``chat_id``、单聊按 ``user_id``），按最近活跃倒序；
        * ``last_message`` 优先取 ``chat_last_message``（闲聊 / 被拒 / 事件也有正文，
          已打码、最多 40 字），没有时回退 ``msg_ledger`` 最新一条；
        * 显示名优先级：别名 > 台账名称 > 最近消息推断 > ``未命名群 / 单聊 · 尾号``；
        * 绑定来自 ``chat_org_binding``（只读 active 行），名称取 ``org_catalog.seller_name``；
        * **不返回税号**：``org_id`` 只作为前端勾选值，不展示；主体只显示企业名称。
        """
        now = self.clock.now()
        with self._conn() as conn:
            orgs = [
                {"org_id": str(row["org_id"]), "seller_name": str(row["seller_name"])}
                for row in conn.execute(
                    "SELECT org_id, seller_name FROM org_catalog"
                    " WHERE tenant_id = ? AND status = 'active'"
                    " ORDER BY seller_name, org_id",
                    (self.tenant_id,),
                )
            ]
            sessions = [
                dict(row)
                for row in conn.execute(
                    """
                    WITH seen AS (
                        SELECT chat_type,
                               CASE WHEN chat_type = 'group' THEN chat_id ELSE user_id END AS session_key,
                               chat_id, user_id, received_at, msg_type, text,
                               ROW_NUMBER() OVER (
                                   PARTITION BY chat_type,
                                                CASE WHEN chat_type = 'group' THEN chat_id ELSE user_id END
                                   ORDER BY received_at DESC, event_id DESC
                               ) AS rn
                          FROM msg_ledger
                    )
                    SELECT s.chat_type, s.session_key, s.chat_id, s.user_id, s.received_at,
                           s.msg_type, s.text,
                           (SELECT m.chat_name FROM msg_ledger m
                             WHERE m.chat_type = s.chat_type
                               AND (CASE WHEN m.chat_type = 'group' THEN m.chat_id ELSE m.user_id END)
                                   = s.session_key
                               AND m.chat_name IS NOT NULL AND trim(m.chat_name) <> ''
                             ORDER BY m.received_at DESC, m.event_id DESC
                             LIMIT 1) AS chat_name,
                           (SELECT m.user_name FROM msg_ledger m
                             WHERE m.chat_type = s.chat_type
                               AND (CASE WHEN m.chat_type = 'group' THEN m.chat_id ELSE m.user_id END)
                                   = s.session_key
                               AND m.user_name IS NOT NULL AND trim(m.user_name) <> ''
                             ORDER BY m.received_at DESC, m.event_id DESC
                             LIMIT 1) AS user_name
                      FROM seen s
                     WHERE s.rn = 1 AND s.session_key <> ''
                     ORDER BY s.received_at DESC, s.session_key
                    """
                )
            ]
            # 名称可能只出现在部分帧里：上面按会话取「最近一次非空名称」，
            # 而不是只取最近一条消息的 chat_name（会话最后一条恰好没名字时不会把名字抹掉）。
            aliases = self.aliases.all(conn, self.tenant_id)
            # 「最近消息」优先新表（闲聊 / 被拒也有正文），没有时回退 msg_ledger。
            recent_messages = self.last_messages.all(conn, self.tenant_id)
            binding_rows = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT b.chat_type, b.chat_id, b.user_id, b.scope, b.org_id, b.is_default,
                           o.seller_name, o.status AS org_status
                      FROM chat_org_binding b
                      LEFT JOIN org_catalog o
                             ON o.tenant_id = b.tenant_id AND o.org_id = b.org_id
                     WHERE b.tenant_id = ? AND b.status = 'active'
                     ORDER BY b.chat_type, b.chat_id, b.user_id, b.scope, b.org_id
                    """,
                    (self.tenant_id,),
                )
            ]

        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for row in binding_rows:
            key = (str(row["chat_type"]), str(row["chat_id"] or row["user_id"]))
            bucket = grouped.setdefault(key, {"scope": "none", "bindings": []})
            if row["scope"] == "all":
                bucket["scope"] = "all"
                continue
            if bucket["scope"] != "all":
                bucket["scope"] = "org"
            bucket["bindings"].append(
                {
                    "org_id": str(row["org_id"]),
                    "seller_name": str(row["seller_name"] or "（主体已停用）"),
                    "is_default": bool(row["is_default"]),
                }
            )

        items: list[dict[str, Any]] = []
        for row in sessions:
            chat_type = str(row["chat_type"])
            key = (chat_type, str(row["session_key"]))
            bucket = grouped.get(key) or {"scope": "none", "bindings": []}
            if bucket["scope"] == "all":
                bound_label = "全绑定（本机构全部生效主体）"
            elif bucket["bindings"]:
                bound_label = "、".join(item["seller_name"] for item in bucket["bindings"])
            else:
                bound_label = "未绑定"
            alias_text = aliases.get(key)
            recent = recent_messages.get(key)
            if recent is not None:
                msg_type = str(recent["msg_type"] or "")
                msg_text = str(recent["text"] or "")
                msg_truncated = bool(recent["truncated"])
                last_at = recent["received_at"]
            else:
                # 回退台账：闲聊车道在台账里没有正文（D-17），只能显示「（暂无消息）」。
                msg_type = str(row["msg_type"] or "")
                msg_text = str(row["text"] or "")
                msg_truncated = None
                last_at = row["received_at"]
            name_label = session_label(
                chat_type,
                alias=alias_text,
                chat_name=row["chat_name"],
                user_name=row["user_name"],
                session_key=key[1],
                last_message_text=msg_text if msg_type == "text" else None,
            )
            items.append(
                {
                    "chat_type": chat_type,
                    "chat_id": str(row["chat_id"] or ""),
                    "user_id": str(row["user_id"] or ""),
                    "session_key": key[1],
                    "display_id": key[1],
                    "name": name_label["name"],
                    "name_source": name_label["name_source"],
                    "alias": alias_text or None,
                    "ledger_chat_name": str(row["chat_name"] or ""),
                    "ledger_user_name": str(row["user_name"] or ""),
                    "last_active_at": last_at,
                    "last_message": {
                        "msg_type": msg_type,
                        **_last_message_preview(msg_type, msg_text, msg_truncated),
                        "at": last_at,
                        "age_seconds": _age_seconds(last_at, now),
                    },
                    "scope": bucket["scope"],
                    "bindings": bucket["bindings"],
                    "bound_label": bound_label,
                }
            )

        return {
            "now": iso(now),
            "note": (
                "会话绑定只是「这个群能用哪几家」，不等于给人授权；"
                "人还得被授权才能开。"
            ),
            "sessions": items,
            "orgs": orgs,
        }

    # --- 单位库（单位 ↔ 会话 双向管理）---------------------------------------

    def orgs(self) -> dict[str, Any]:
        """「单位库」页：单位全量（含停用）+ 会话清单 + 已绑定会话。

        * 税号 / 登录手机号**返回明文**（用户明确要求，且只在本机回环看板可见）；
        * 密码只返回 ``has_password``，密文不出服务端；点「显示」才走单独的解密接口；
        * 每个单位的 ``bound_sessions`` 与「会话绑定」页读的是同一张
          ``chat_org_binding``，所以任一侧改完，另一侧刷新即一致。
        """
        session_view = self.chat_bindings()
        sessions = session_view["sessions"]
        with self._conn() as conn:
            rows = [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT org_id, seller_name, seller_tax_no, login_phone,
                           default_invoice_type, status, enabled, updated_at,
                           CASE WHEN password_cipher IS NULL OR password_cipher = ''
                                THEN 0 ELSE 1 END AS has_password
                      FROM org_catalog
                     WHERE tenant_id = ?
                     ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,
                              seller_name, org_id
                    """,
                    (self.tenant_id,),
                )
            ]

        for org in rows:
            bound = []
            for session in sessions:
                names = {
                    str(item.get("org_id"))
                    for item in session.get("bindings") or []
                }
                if str(org["org_id"]) in names:
                    bound.append(
                        {
                            "chat_type": session["chat_type"],
                            "chat_id": session["chat_id"],
                            "user_id": session["user_id"],
                            "session_key": session["session_key"],
                            "name": session["name"],
                            "scope": session["scope"],
                        }
                    )
            org["has_password"] = bool(org["has_password"])
            org["enabled"] = bool(org["enabled"])
            org["bound_sessions"] = bound
            org["bound_count"] = len(bound)
            org["bound_label"] = (
                "、".join(
                    f"{item['name']}（{'群' if item['chat_type'] == 'group' else '单聊'}）"
                    for item in bound
                )
                if bound
                else "未绑定"
            )

        return {
            "now": iso(self.clock.now()),
            "note": (
                "单位库与会话列表写同一张 chat_org_binding：任一侧改完，另一侧刷新即可见。"
                "税号/手机号/密码只在本机看板展示，密码默认打码。"
            ),
            "orgs": rows,
            "sessions": sessions,
        }

    # --- 任务看板 -----------------------------------------------------------

    def board(self) -> dict[str, Any]:
        now = self.clock.now()
        with self._conn() as conn:
            counts = {
                str(row["state"]): int(row["n"])
                for row in conn.execute("SELECT state, COUNT(*) AS n FROM invoice_task GROUP BY state")
            }
            rows = [
                dict(row)
                for row in conn.execute(
                    f"SELECT {_TASK_COLUMNS} FROM invoice_task t ORDER BY t.updated_at DESC LIMIT ?",
                    (BOARD_SCAN_LIMIT,),
                )
            ]
        grouped: dict[str, list[dict[str, Any]]] = {state: [] for state in ALL_STATES}
        for row in rows:
            state = str(row["state"])
            bucket = grouped.setdefault(state, [])
            if len(bucket) < BOARD_TASK_LIMIT_PER_STATE:
                bucket.append(self._summary(row, now))
        for bucket in grouped.values():
            bucket.sort(key=lambda item: item["age_seconds"], reverse=True)

        return {
            "now": iso(now),
            "states": [
                {
                    "state": state,
                    "label": STATE_LABELS.get(state, state),
                    "required": state in REQUIRED_STATES,
                    "terminal": state in TERMINAL_STATES,
                    "count": counts.get(state, 0),
                    "tasks": grouped.get(state, []),
                    "truncated": counts.get(state, 0) > len(grouped.get(state, [])),
                }
                for state in ALL_STATES
            ],
        }

    # --- 待办队列 -----------------------------------------------------------

    def todo(self) -> dict[str, Any]:
        now = self.clock.now()
        with self._conn() as conn:
            rows = [
                dict(row)
                for row in conn.execute(
                    f"SELECT {_TASK_COLUMNS} FROM invoice_task t ORDER BY t.updated_at DESC LIMIT ?",
                    (BOARD_SCAN_LIMIT,),
                )
            ]

        need_org: list[dict[str, Any]] = []
        wait_auth: list[dict[str, Any]] = []
        unknown: list[dict[str, Any]] = []
        backfill: list[dict[str, Any]] = []

        for row in rows:
            state = str(row["state"])
            if state == "NEED_ORG":
                item = self._summary(row, now)
                item["hint"] = "在群里点选开票主体（点选凭证 5 分钟有效）；看板不提供改主体入口"
                item["actions"] = []
                need_org.append(item)
            elif state == "WAIT_AUTH":
                item = self._summary(row, now)
                item["hint"] = "等待登录态恢复 / 验证码；到期会落 CANCELLED 或 FAILED_FINAL"
                item["actions"] = []
                wait_auth.append(item)
            elif state == "UNKNOWN":
                item = self._summary(row, now)
                item["hint"] = "到税局核对结果后落定：成功或最终失败，必须写对账依据"
                item["actions"] = ["reconcile_unknown"]
                unknown.append(item)
            elif state == "SUCCEEDED" and str(row["archive_state"]) in ("PENDING", "ARCHIVE_FAILED"):
                item = self._summary(row, now)
                if row["archive_state"] == "PENDING":
                    item["hint"] = "已开票但缺发票产物：补录 PDF（可选 OFD/XML）后可重发"
                    item["actions"] = ["backfill"]
                else:
                    item["hint"] = "存档写入失败（单向状态，不能自动重试）：需人工核对后整单处置"
                    item["actions"] = []
                backfill.append(item)

        groups = [
            {
                "key": "need_org",
                "title": "选主体",
                "description": "主体未定，业务侧等群里点选后继续",
                "items": need_org,
            },
            {
                "key": "wait_auth",
                "title": "等授权",
                "description": "登录态/验证码相关挂起",
                "items": wait_auth,
            },
            {
                "key": "unknown",
                "title": "UNKNOWN 对账",
                "description": "已提交但结果未确定，只能人工对账落定",
                "items": unknown,
            },
            {
                "key": "backfill",
                "title": "补录",
                "description": "已开票但缺产物（PDF/OFD/XML）",
                "items": backfill,
            },
        ]
        return {"now": iso(now), "total": sum(len(group["items"]) for group in groups), "groups": groups}

    # --- 台账 ---------------------------------------------------------------

    def tasks(
        self,
        *,
        states: Sequence[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: str | int | None = None,
        offset: str | int | None = None,
    ) -> dict[str, Any]:
        now = self.clock.now()
        where: list[str] = []
        params: list[Any] = []
        if states:
            for state in states:
                if state not in ALL_STATES:
                    raise AppError("CONSOLE_BAD_QUERY", f"未知状态：{state}", doc_ref="§2.10", exit_code=2)
            where.append(f"t.state IN ({', '.join('?' for _ in states)})")
            params.extend(states)
        if since:
            where.append("t.created_at >= ?")
            params.append(_parse_bound(since, end=False))
        if until:
            where.append("t.created_at <= ?")
            params.append(_parse_bound(until, end=True))
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        page_size = _limit(limit, LEDGER_DEFAULT_LIMIT)
        try:
            start = int(offset or 0)
        except (TypeError, ValueError) as exc:
            raise AppError("CONSOLE_BAD_QUERY", "offset 不是整数", doc_ref="§2.10", exit_code=2) from exc
        if start < 0:
            raise AppError("CONSOLE_BAD_QUERY", "offset 不得为负", doc_ref="§2.10", exit_code=2)

        with self._conn() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS n FROM invoice_task t{clause}", params).fetchone()["n"])
            rows = [
                dict(row)
                for row in conn.execute(
                    f"SELECT {_TASK_COLUMNS} FROM invoice_task t{clause} "
                    "ORDER BY t.created_at DESC, t.task_id LIMIT ? OFFSET ?",
                    [*params, page_size, start],
                )
            ]
        return {
            "now": iso(now),
            "total": total,
            "limit": page_size,
            "offset": start,
            "items": [self._summary(row, now) for row in rows],
        }

    def task_detail(self, task_id: str) -> dict[str, Any]:
        now = self.clock.now()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM invoice_task WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise AppError("CONSOLE_NOT_FOUND", f"任务不存在：{task_id}", doc_ref="§2.10", exit_code=4)
            transitions = [
                dict(item)
                for item in conn.execute(
                    "SELECT seq, from_state, to_state, event, by, reason, evidence_ref, at, applied"
                    " FROM state_transition WHERE task_id = ? ORDER BY seq",
                    (task_id,),
                )
            ]
            objects = [
                dict(item)
                for item in conn.execute(
                    "SELECT kind, rel_path, sha256, bytes, archive_state, written_at, verified_at"
                    " FROM archive_object WHERE task_id = ? ORDER BY kind",
                    (task_id,),
                )
            ]
            audits = [
                dict(item)
                for item in conn.execute(
                    "SELECT at, actor, action, outcome, error_code FROM audit_event"
                    " WHERE task_id = ? ORDER BY id DESC LIMIT 50",
                    (task_id,),
                )
            ]
        task = dict(row)
        for field in ("org_pending", "suspend", "reconcile", "items", "quote_result", "state_history"):
            task[field] = _loads(task.pop(f"{field}_json", None))
        task.pop("lock_key", None)          # 锁键不展示（只用于防重复，不是业务信息）
        summary = self._summary(dict(row), now)
        summary.pop("buyer_name", None)
        summary.pop("buyer_tax_no_masked", None)
        return {
            "now": iso(now),
            "task": {
                **task,
                "buyer_name": row["buyer_name"],
                "buyer_tax_no": row["buyer_tax_no"],
                "amount_display": yuan(int(row["amount_with_tax"] or 0)),
                "age_seconds": summary["age_seconds"],
                "state_since": summary["state_since"],
            },
            "transitions": transitions,
            "archive_objects": objects,
            "audit": audits,
        }

    # --- 备份健康 -----------------------------------------------------------

    def health_report(self) -> dict[str, Any]:
        now = self.clock.now()
        now_iso = iso(now)
        with self._conn() as conn:
            snapshot = self.health.latest_snapshot(conn)
            last_backup = self.health.latest_backup(conn)
            verified_at = self.health.last_verified_readable_at(conn)
            stage, age = self.health.backup_stage(
                conn, now_iso, freeze_after_days=self.settings.backup_freeze_after_days
            )
            recent = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, kind, started_at, finished_at, status, bytes, verify_ok,"
                    " error_code, artifact_rel_path FROM backup_run ORDER BY id DESC LIMIT 5"
                )
            ]
            flags = {
                str(row["name"]): str(row["value"])
                for row in conn.execute("SELECT name, value FROM runtime_flag ORDER BY name")
            }

        disks = [self._disk(self.db_path.parent), self._disk(self.archive_path)]
        alerts = list(snapshot.get("alerts") if snapshot else [])
        if last_backup is None and not any(str(item.get("code", "")).startswith("BACKUP") for item in alerts):
            alerts.append(
                {
                    "code": "BACKUP_NEVER",
                    "severity": "warn",
                    "detail": "还没有一次成功的备份（last_verified_readable_at 为空）",
                }
            )

        return {
            "now": now_iso,
            "last_backup": None
            if last_backup is None
            else {
                "id": last_backup.get("id"),
                "kind": last_backup.get("kind"),
                "finished_at": last_backup.get("finished_at"),
                "bytes": last_backup.get("bytes"),
                "verify_ok": bool(last_backup.get("verify_ok")),
                "artifact_rel_path": last_backup.get("artifact_rel_path"),
            },
            "last_verified_readable_at": verified_at,
            "backup_age_days": age,
            "backup_stage": stage,
            "freeze_after_days": self.settings.backup_freeze_after_days,
            "snapshot_at": None if snapshot is None else snapshot.get("snapshot_at"),
            "integrity_ok": None if snapshot is None else snapshot.get("integrity_ok") == 1,
            "backup_key_ok": None if snapshot is None else snapshot.get("backup_key_ok") == 1,
            "disks": disks,
            "min_free_pct": self.settings.disk_min_free_pct,
            "warn_free_pct": self.settings.disk_warn_pct,
            "alerts": alerts,
            "recent_backup_runs": recent,
            "runtime_flags": flags,
        }

    @staticmethod
    def _disk(path: Path) -> dict[str, Any]:
        target = Path(path)
        probe = target if target.exists() else target.parent
        try:
            usage = shutil.disk_usage(probe)
        except OSError:
            return {"path": str(target), "free_bytes": None, "total_bytes": None, "free_pct": None}
        return {
            "path": str(target),
            "free_bytes": usage.free,
            "total_bytes": usage.total,
            "free_pct": round(usage.free / usage.total * 100, 2) if usage.total else None,
        }

    # --- 审计 ---------------------------------------------------------------

    def audit(
        self,
        *,
        task_id: str | None = None,
        action: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: str | int | None = None,
    ) -> dict[str, Any]:
        where: list[str] = []
        params: list[Any] = []
        if task_id:
            where.append("task_id = ?")
            params.append(task_id)
        if action:
            where.append("action = ?")
            params.append(action)
        if since:
            where.append("at >= ?")
            params.append(_parse_bound(since, end=False))
        if until:
            where.append("at <= ?")
            params.append(_parse_bound(until, end=True))
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        page_size = _limit(limit, AUDIT_DEFAULT_LIMIT)
        with self._conn() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) AS n FROM audit_event{clause}", params).fetchone()["n"])
            rows = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, at, trace_id, task_id, event_id, actor, action, object_type,"
                    f" object_id, outcome, error_code, detail_json FROM audit_event{clause}"
                    " ORDER BY id DESC LIMIT ?",
                    [*params, page_size],
                )
            ]
        items = []
        for row in rows:
            item = dict(row)
            item["detail"] = _loads(item.pop("detail_json", None))
            items.append(item)
        return {"total": total, "limit": page_size, "items": items}

    def audit_actions(self) -> dict[str, Any]:
        with self._conn() as conn:
            rows = [
                {"action": str(row["action"]), "count": int(row["n"])}
                for row in conn.execute(
                    "SELECT action, COUNT(*) AS n FROM audit_event GROUP BY action ORDER BY action"
                )
            ]
        return {"items": rows}

    # --- 短链（能力 URL）----------------------------------------------------

    def short_link(self, code: str) -> dict[str, Any] | None:
        """短链目标：未撤销、未过期才返回；否则 None（按 404 处理）。"""
        now_iso = iso(self.clock.now())
        with self._conn() as conn:
            row = conn.execute(
                "SELECT code, task_id, kind, rel_path, created_at, expires_at, revoked_at"
                " FROM console_short_link WHERE code = ?",
                (code,),
            ).fetchone()
        if row is None:
            return None
        item = dict(row)
        if item.get("revoked_at"):
            return None
        expires = item.get("expires_at")
        if isinstance(expires, str) and expires <= now_iso:
            return None
        return item

    # --- 行 → 摘要 ----------------------------------------------------------

    def _summary(self, row: Mapping[str, Any], now: datetime) -> dict[str, Any]:
        since = row.get("state_since") or row.get("created_at")
        try:
            age = int(max((now - parse_iso(str(since))).total_seconds(), 0))
        except (TypeError, ValueError):
            since = row.get("created_at")
            age = 0
        task_id = str(row["task_id"])
        return {
            "task_id": task_id,
            "task_tail6": task_id[-6:],
            "state": str(row["state"]),
            "buyer_name": mask_name(str(row.get("buyer_name") or "")),
            "buyer_tax_no_masked": _mask_tax_no(row.get("buyer_tax_no")),
            "seller_name": str(row.get("seller_name") or ""),
            "org_id": row.get("org_id"),
            "invoice_type": row.get("invoice_type"),
            "amount_with_tax": int(row.get("amount_with_tax") or 0),
            "amount_display": yuan(int(row.get("amount_with_tax") or 0)),
            "archive_state": row.get("archive_state"),
            "invoice_no": row.get("invoice_no"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "terminal_at": row.get("terminal_at"),
            "state_since": since,
            "age_seconds": age,
            "expire_at": self._expire_at(row),
            "has_pdf": bool(row.get("pdf_path")),
            "last_error_code": row.get("last_error_code"),
            "actions": self._allowed_actions(row),
        }

    @staticmethod
    def _expire_at(row: Mapping[str, Any]) -> str | None:
        pending = _loads(row.get("org_pending_json"))
        if isinstance(pending, Mapping) and pending.get("expire_at"):
            return str(pending["expire_at"])
        suspend = _loads(row.get("suspend_json"))
        if isinstance(suspend, Mapping) and suspend.get("resume_deadline"):
            return str(suspend["resume_deadline"])
        return None

    @staticmethod
    def _allowed_actions(row: Mapping[str, Any]) -> list[str]:
        state = str(row["state"])
        if state == "SUCCEEDED" and row.get("archive_state") == "ARCHIVED" and row.get("pdf_path"):
            return ["resend_pdf", "regenerate_short_link"]
        if state == "SUCCEEDED" and row.get("archive_state") == "PENDING":
            return ["backfill"]
        if state == "UNKNOWN":
            return ["reconcile_unknown"]
        return []


