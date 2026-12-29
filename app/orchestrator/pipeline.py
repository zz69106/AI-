"""M2 开票业务层：一条消息 → 一个任务 → 主体绑定 → 试算 → 草稿 → 待确认。

S2 把「真实意图解析」接到了 ``IntentResolver``：本模块只接收已经过模型 + 代码校验的
``InvoiceExtraction``，不再自己做正则解析，也不判断车道。

刻意没做（属后续阶段）：
- 澄清后的多轮续填（S2 只落 ``NEED_CLARIFY`` 并追问一次）；
- 确认/撤回、``WAIT_AUTH``、``SUBMITTING`` 与 ``UNKNOWN`` 的落定；
- 日累计限额、票据产物落盘与分发。
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Mapping

from contracts.validator import (
    ContractValidationError,
    compute_lock_key,
    validate_ticket_redeem,
)

from app.archive.state import ARCHIVED
from app.clock import Clock, iso, parse_iso, plus
from app.domain.state_machine import StateMachine
from app.errors import AppError
from app.gateway.reply import Reply
from app.orchestrator.money import split_amount, yuan
from app.orchestrator.org_binding import OrgResolution, OrgResolver
from app.orchestrator.ports import (
    AuthPort,
    ConfirmPort,
    ConfirmRequest,
    ConfirmResult,
    DraftPort,
    DraftRequest,
    DraftResult,
    LemonPort,
)
from app.orchestrator.slots import InvoiceExtraction
from app.security.redact import redact
from app.storage.db import Database
from app.storage.repo_binding import ChatBindingRepo
from app.storage.repo_health import HealthRepo
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_org import OrgRepo
from app.storage.repo_task import TaskRepo
from app.storage.repo_ticket import TicketRepo

ORG_PENDING_MINUTES = 30
TICKET_TTL_SECONDS = 300

# 真提交开票（不可逆动作）相关常量
CONFIRM_TOKEN = "确认开票"
CONFIRM_LOCK_MINUTES = 5
CONFIRM_RETRY_STATES = frozenset({"FAILED_RETRYABLE", "WAIT_AUTH"})
WAIT_AUTH_MINUTES = 15


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def mask_name(name: str) -> str:
    if len(name) <= 2:
        return name[:1] + "*"
    return name[:2] + "*" * (len(name) - 3) + name[-1]


class InvoicePipeline:
    def __init__(
        self,
        *,
        db: Database,
        state_machine: StateMachine,
        tasks: TaskRepo,
        tickets: TicketRepo,
        orgs: OrgRepo,
        ledger: LedgerRepo,
        health: HealthRepo,
        lemon: LemonPort,
        settings: Any,
        clock: Clock,
        archive: Any | None = None,
        bindings: ChatBindingRepo | None = None,
        submit: ConfirmPort | None = None,
        auth: AuthPort | None = None,
        draft: DraftPort | None = None,
    ) -> None:
        self.db = db
        self.sm = state_machine
        self.tasks = tasks
        self.tickets = tickets
        self.orgs = orgs
        self.ledger = ledger
        self.health = health
        self.lemon = lemon
        self.settings = settings
        self.clock = clock
        self.archive = archive
        self.bindings = bindings
        self.org_resolver = (
            OrgResolver(orgs=orgs, bindings=bindings) if bindings is not None else None
        )
        # 提交端口与登录态端口都可注入；未装配时 confirm 直接拒绝，不拿桩糊过去
        self.submit = submit if submit is not None else getattr(lemon, "confirm", None)
        self.auth = auth
        # 草稿端口：配置 lemon.mode=real 时由启动装配注入真 CLI，否则沿用 lemon（桩）
        self.draft_port = draft

    def _now(self) -> str:
        return iso(self.clock.now())

    # --- 1. 接收 → 任务（NEED_ORG / NEED_CLARIFY）----------------------------

    def start(
        self,
        event: Mapping[str, Any],
        *,
        extraction: InvoiceExtraction,
        tool_calls: tuple[Mapping[str, Any], ...] = (),
        model_input_hash: str = "",
        model_output_hash: str = "",
    ) -> dict[str, Any]:
        """模型已判定开票且槽位齐全：建任务并停在 ``NEED_ORG``。"""
        with self.db.transaction() as tx:
            gate = self._gate(tx)
        if gate is not None:
            raise gate
        if extraction.missing or extraction.amount_with_tax is None:
            raise AppError("ORC-001", "槽位缺失：需要「购方 + 含税金额」", doc_ref="§3.5")
        if extraction.amount_with_tax > self.settings.max_amount_per_invoice:
            raise AppError(
                "INV-2002",
                f"单笔金额 {yuan(extraction.amount_with_tax)} 超过上限 "
                f"{yuan(self.settings.max_amount_per_invoice)}",
                doc_ref="§3.5",
            )

        now = self._now()
        rate = self.settings.tax_rate_for(extraction.item_name)
        net, tax = split_amount(extraction.amount_with_tax, rate)
        items = [
            {
                "line_no": 1,
                "name": extraction.item_name,
                "unit": "项",
                "qty": 1,
                "unit_price": net,
                "tax_rate": float(rate),
                "amount": net,
                "tax_amount": tax,
            }
        ]
        document = self._base_document(
            event,
            extraction=extraction,
            items=items,
            amount_total=net,
            tax_total=tax,
            amount_with_tax=extraction.amount_with_tax,
            now=now,
            tool_calls=tool_calls,
            model_input_hash=model_input_hash,
            model_output_hash=model_output_hash,
        )
        document["org_pending"] = {
            "since": now,
            "expire_at": iso(plus(self.clock.now(), minutes=ORG_PENDING_MINUTES)),
        }
        envelope = {
            "corpid": event["corpid"],
            "chat_id": event["chat_id"],
            "chat_type": event["chat_type"],
            "initiator_user_id": event["user_id"],
        }
        return self.sm.create(
            document,
            envelope,
            steps=[
                ("RECEIVED", "ingress", event["user_id"]),
                ("PARSED", "parse", "system"),
                ("NEED_ORG", "need_org", "system"),
            ],
        )

    # --- 1.1 会话主体解析（群 / 单聊 → 开票主体匹配库）----------------------

    def resolve_org(self, event: Mapping[str, Any]) -> OrgResolution:
        """按「会话范围 C ∩ 用户可开 U」解析主体；不建任务、不写 ticket。"""
        if self.org_resolver is None:
            raise AppError(
                "CHAT_BIND_NOT_CONFIGURED",
                "当前装配未启用会话主体绑定（缺少 ChatBindingRepo）",
                doc_ref="S7",
            )
        with self.db.transaction() as tx:
            return self.org_resolver.resolve(
                tx,
                tenant_id=self.settings.tenant_id,
                chat_type=str(event["chat_type"]),
                chat_id=event.get("chat_id"),
                user_id=str(event["user_id"]),
            )

    def begin(
        self,
        event: Mapping[str, Any],
        *,
        extraction: InvoiceExtraction,
        tool_calls: tuple[Mapping[str, Any], ...] = (),
        model_input_hash: str = "",
        model_output_hash: str = "",
        resolution: OrgResolution | None = None,
    ) -> dict[str, Any]:
        """建单并按解析结果落主体：1 家自动定，N 家等 1v1 序号，0 家在建单前拒绝。"""
        resolution = resolution or self.resolve_org(event)
        if resolution.is_reject:
            raise resolution.as_error()
        task = self.start(
            event,
            extraction=extraction,
            tool_calls=tool_calls,
            model_input_hash=model_input_hash,
            model_output_hash=model_output_hash,
        )
        self._stage_choices(task["task_id"], resolution)
        if resolution.is_auto:
            return self._auto_bind(task["task_id"], resolution, event)
        return self.task(task["task_id"])

    def _stage_choices(self, task_id: str, resolution: OrgResolution) -> None:
        """把候选写进 ``org_pending``；群里不展示，只用于发起人 1v1 序号选择。"""
        now = self._now()
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
            envelope = self.tasks.envelope_of(tx, task_id)
            if task["state"] != "NEED_ORG":
                return
            pending = dict(task.get("org_pending") or {})
            pending.update(
                {
                    "selection": "private",
                    "scope": resolution.scope,
                    "binding_count": resolution.binding_count,
                    "candidates": [item.as_dict() for item in resolution.candidates],
                }
            )
            task["org_pending"] = pending
            task["updated_at"] = now
            self.tasks.update(tx, task)
            self.ledger.audit(
                tx,
                at=now,
                actor="system",
                action="org.candidates",
                outcome="ok",
                trace_id=task.get("trace_id"),
                task_id=task_id,
                event_id=task.get("event_id"),
                corpid=envelope.get("corpid"),
                chat_id=envelope.get("chat_id"),
                user_id=envelope.get("initiator_user_id"),
                lane="transaction",
                object_type="invoice_task",
                object_id=task_id,
                detail={"count": len(resolution.candidates), "scope": resolution.scope},
            )

    def _auto_bind(
        self, task_id: str, resolution: OrgResolution, event: Mapping[str, Any]
    ) -> dict[str, Any]:
        """唯一候选：出一张 ticket 并立即兑换，任务从 NEED_ORG 落到 PARSED。"""
        candidate = resolution.candidates[0]
        ticket = self.issue_ticket(
            task_id,
            org_id=candidate.org_id,
            source="private_chat",
            issued_by="system:chat_binding",
            user_id=str(event["user_id"]),
            chat_id_at_issue=str(event.get("chat_id") or ""),
        )
        return self.redeem_ticket(ticket["ticket_id"], redeemed_by=str(event["user_id"]))

    def pending_selection(self, *, user_id: str) -> dict[str, Any] | None:
        """单聊取候选：本人名下最近一条未过期的「主体待定」任务。

        群聊任务同样能取到——「群里被回主体待定 → 私聊发任意内容列候选」走的就是这里。
        只按 ``initiator_user_id`` 过滤：不会串到别人的单聊，也不会串到别的群。

        没有 pending（或已全部过期）返回 ``None``，调用方按普通对话处理。
        """
        with self.db.transaction() as tx:
            rows = self.tasks.pending_org_tasks(
                tx, tenant_id=self.settings.tenant_id, user_id=user_id
            )
        now = self.clock.now()
        valid: list[dict[str, Any]] = []
        for row in rows:
            pending = row.get("org_pending") or {}
            if not pending.get("candidates"):
                continue
            expire_at = pending.get("expire_at")
            if expire_at and parse_iso(str(expire_at)) <= now:
                continue
            valid.append(row)
        if not valid:
            return None

        latest = valid[0]
        payload = self.private_choices(str(latest["task_id"]), user_id=user_id)
        payload.update(
            {
                "origin_chat_type": latest["chat_type"],
                "origin_chat_id": latest["chat_id"],
                "pending_count": len(valid),
            }
        )
        return payload

    def private_choices(self, task_id: str, *, user_id: str) -> dict[str, Any]:
        """发起人 1v1 取序号列表；非发起人、无待选名单、已过期都明确拒绝。"""
        now = self.clock.now()
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
            envelope = self.tasks.envelope_of(tx, task_id)
            if str(envelope.get("initiator_user_id")) != str(user_id):
                raise AppError(
                    "CHAT_BIND_NOT_INITIATOR",
                    "主体选项只发给该任务的发起人，其他人不能查看",
                    doc_ref="S7",
                )
            if task["state"] != "NEED_ORG":
                raise AppError(
                    "CHAT_BIND_NO_PENDING_SELECTION",
                    f"任务当前状态 {task['state']}，没有待确认的主体选项",
                    doc_ref="S7",
                )
            pending = task.get("org_pending") or {}
            candidates = list(pending.get("candidates") or [])
            if not candidates:
                raise AppError(
                    "CHAT_BIND_NO_PENDING_SELECTION", "任务没有待确认的主体选项", doc_ref="S7"
                )
            expire_at = pending.get("expire_at")
            if expire_at and parse_iso(str(expire_at)) <= now:
                raise AppError(
                    "CHAT_BIND_SELECTION_EXPIRED",
                    "主体选项已过期，请重新发起开票请求",
                    doc_ref="S7",
                )

        minutes = 0
        if expire_at:
            remaining = (parse_iso(str(expire_at)) - now).total_seconds()
            minutes = max(1, int((remaining + 59) // 60))
        header = (
            f"请回复序号选择开票主体（约 {minutes} 分钟内有效）："
            if minutes
            else "请回复序号选择开票主体："
        )
        lines = [header]
        for index, item in enumerate(candidates, start=1):
            lines.append(f"{index}. {item['seller_name']}")
        return {
            "task_id": task_id,
            "expire_at": expire_at,
            "candidates": candidates,
            "prompt": "\n".join(lines),
        }

    def choose_org(
        self, task_id: str, *, index: int, user_id: str
    ) -> dict[str, Any]:
        """发起人按序号选择：此时才出 1 张 ticket，并在同一次调用里立即兑换。"""
        payload = self.private_choices(task_id, user_id=user_id)
        candidates = payload["candidates"]
        if not isinstance(index, int) or index < 1 or index > len(candidates):
            raise AppError(
                "CHAT_BIND_INDEX_INVALID",
                f"序号必须在 1..{len(candidates)} 之间，收到 {index!r}",
                doc_ref="S7",
            )
        candidate = candidates[index - 1]
        ticket = self.issue_ticket(
            task_id,
            org_id=str(candidate["org_id"]),
            source="private_chat",
            issued_by="system:chat_binding",
            user_id=user_id,
            chat_id_at_issue="",
        )
        return self.redeem_ticket(ticket["ticket_id"], redeemed_by=user_id)

    def create_clarify(
        self,
        event: Mapping[str, Any],
        *,
        extraction: InvoiceExtraction,
        tool_calls: tuple[Mapping[str, Any], ...] = (),
        model_input_hash: str = "",
        model_output_hash: str = "",
    ) -> dict[str, Any]:
        """模型已进开票车道但槽位不全：建 ``NEED_CLARIFY`` 任务，不占锁。"""
        with self.db.transaction() as tx:
            gate = self._gate(tx)
        if gate is not None:
            raise gate
        now = self._now()
        document = self._base_document(
            event,
            extraction=extraction,
            items=[],
            amount_total=0,
            tax_total=0,
            amount_with_tax=extraction.amount_with_tax or 0,
            now=now,
            tool_calls=tool_calls,
            model_input_hash=model_input_hash,
            model_output_hash=model_output_hash,
        )
        envelope = {
            "corpid": event["corpid"],
            "chat_id": event["chat_id"],
            "chat_type": event["chat_type"],
            "initiator_user_id": event["user_id"],
        }
        return self.sm.create(
            document,
            envelope,
            steps=[
                ("RECEIVED", "ingress", event["user_id"]),
                (
                    "NEED_CLARIFY",
                    "clarify",
                    "system",
                    "missing=" + ",".join(extraction.missing or ("unknown",)),
                ),
            ],
        )

    def _base_document(
        self,
        event: Mapping[str, Any],
        *,
        extraction: InvoiceExtraction,
        items: list[dict[str, Any]],
        amount_total: int,
        tax_total: int,
        amount_with_tax: int,
        now: str,
        tool_calls: tuple[Mapping[str, Any], ...],
        model_input_hash: str,
        model_output_hash: str,
    ) -> dict[str, Any]:
        document: dict[str, Any] = {
            "schema_version": "invoice_task/1",
            "task_id": str(uuid.uuid4()),
            "trace_id": event["trace_id"],
            "event_id": event["event_id"],
            "tenant_id": self.settings.tenant_id,
            "org_id": None,
            "seller_name": "",
            "seller_tax_no": "",
            "invoice_type": extraction.invoice_type,
            "buyer_name": extraction.buyer_name,
            "buyer_tax_no": extraction.buyer_tax_no,
            "buyer_source": "history" if extraction.buyer_verified else "manual",
            "items": items,
            "amount_total": amount_total,
            "tax_total": tax_total,
            "amount_with_tax": amount_with_tax,
            "raw_command": str(event.get("text") or ""),
            "parsed_by": "model",
            "redact_applied": True,
            "degraded": False,
            "confirm_mode": self.settings.confirm_mode,
            "attempt": 0,
            "max_attempt": 3,
            "model_input_hash": model_input_hash or _sha256("model:" + str(event.get("text") or "")),
            "model_output_hash": model_output_hash or _sha256(json.dumps(items, ensure_ascii=False, sort_keys=True)),
            "tool_calls": [dict(item) for item in tool_calls],
            "archive_state": "PENDING",
            "created_at": now,
            "updated_at": now,
            "terminal_at": None,
        }
        if extraction.model_confidence is not None:
            document["model_confidence"] = extraction.model_confidence
        return document

    # --- 2. 点选主体（出票 + 兑换）------------------------------------------

    def issue_ticket(
        self,
        task_id: str,
        *,
        org_id: str,
        source: str,
        issued_by: str,
        user_id: str | None = None,
        chat_id_at_issue: str | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
            org = self.orgs.get_any(tx, self.settings.tenant_id, org_id)
            if org is None:
                raise AppError("INV-2004", f"主体 {org_id} 不在本机构清单内", doc_ref="§2.6")
            if org["status"] != "active":
                raise AppError(
                    "ORG_INACTIVE",
                    f"主体 {org_id} 已停用，不能作为开票主体（历史任务仍可查看，不受影响）",
                    doc_ref="§2.6",
                )
            if task["state"] != "NEED_ORG":
                raise AppError(
                    "INV-2003", f"任务 {task_id} 当前状态 {task['state']}，不允许出点选凭证", doc_ref="§3.7"
                )
            selected_by = user_id or task["initiator_user_id"]
            if not self.orgs.may_select(
                tx, self.settings.tenant_id, user_id=selected_by, org_id=org_id
            ):
                raise AppError(
                    "ORG_NOT_GRANTED",
                    f"{selected_by} 未获主体 {org_id} 的授权（授权已撤销或从未授予），不能选择该主体",
                    doc_ref="§2.6",
                )
            ticket = {
                "schema_version": "org_select_ticket/1",
                "ticket_id": base64.urlsafe_b64encode(secrets.token_bytes(24)).decode().rstrip("="),
                "user_id": selected_by,
                "task_ref": task_id,
                "org_id": org_id,
                "tenant_id": self.settings.tenant_id,
                "issued_at": now,
                "expire_at": iso(plus(self.clock.now(), seconds=TICKET_TTL_SECONDS)),
                "state": "issued",
                "issued_by": issued_by,
                "source": source,
                "task_digest": {
                    "buyer_name": task["buyer_name"],
                    "amount_with_tax": task["amount_with_tax"],
                    "task_ref_tail6": task_id[-6:],
                },
                "chat_id_at_issue": chat_id_at_issue,
            }
            self.tickets.issue(tx, ticket, now=now)
            self.ledger.audit(
                tx,
                at=now,
                actor=issued_by,
                action="ticket.issue",
                outcome="ok",
                trace_id=task["trace_id"],
                task_id=task_id,
                event_id=task["event_id"],
                lane="transaction",
                object_type="org_select_ticket",
                object_id=ticket["ticket_id"],
                detail={"org_id": org_id, "source": source},
            )
        return ticket

    def redeem_ticket(
        self,
        ticket_id: str,
        *,
        redeemed_by: str,
        redeem_mode: str = "self",
        proxy_reason: str | None = None,
    ) -> dict[str, Any]:
        now = self._now()
        with self.db.transaction() as tx:
            ticket = self.tickets.load(tx, ticket_id)
            task = self.tasks.load(tx, ticket["task_ref"])
            envelope = self.tasks.envelope_of(tx, ticket["task_ref"])
            contract_ticket = {k: v for k, v in ticket.items() if v is not None and k != "reissue_count"}
            try:
                validate_ticket_redeem(
                    contract_ticket,
                    user_id=redeemed_by,
                    org_id=ticket["org_id"],
                    tenant_id=self.settings.tenant_id,
                    task=task,
                    now=self.clock.now(),
                )
            except ContractValidationError as exc:
                code = exc.error_codes[0] if exc.error_codes else exc.issues[0].rule
                raise AppError(code, str(exc), doc_ref="§3.7") from exc
            org = self.orgs.get(tx, self.settings.tenant_id, ticket["org_id"])
            if org is None:
                raise AppError("INV-2004", "主体不在本机构清单内", doc_ref="§2.6")

        lock_key = compute_lock_key(
            corpid=envelope["corpid"],
            org_id=ticket["org_id"],
            buyer_tax_no=task["buyer_tax_no"],
            amount_cent=task["amount_with_tax"],
            invoice_type=task["invoice_type"],
            items=task["items"],
        )
        # 单聊没有 chatid：显示层用 single:<user_id> 当会话标识（lock_owner 仅展示，不参与判定）。
        session = envelope["chat_id"] or f"single:{envelope['initiator_user_id']}"
        lock_owner = f"chat={session} user={envelope['initiator_user_id']}"
        expires_at = iso(plus(self.clock.now(), minutes=5))

        def bind(tx: sqlite3.Connection) -> None:
            if not self.tickets.redeem(
                tx,
                ticket_id,
                redeemed_by=redeemed_by,
                redeem_mode=redeem_mode,
                proxy_reason=proxy_reason,
                now=now,
            ):
                raise AppError("INV-2003", "点选凭证已过期、已兑换或已撤销", doc_ref="§3.7")
            self.ledger.audit(
                tx,
                at=now,
                actor=redeemed_by,
                action="ticket.redeem",
                outcome="ok",
                trace_id=task["trace_id"],
                task_id=task["task_id"],
                event_id=task["event_id"],
                lane="transaction",
                object_type="org_select_ticket",
                object_id=ticket_id,
                detail={"org_id": ticket["org_id"], "mode": redeem_mode},
            )
            try:
                self.tasks.acquire_lock(
                    tx,
                    lock_key=lock_key,
                    task_id=task["task_id"],
                    corpid=envelope["corpid"],
                    org_id=ticket["org_id"],
                    lock_owner=lock_owner,
                    acquired_at=now,
                    expires_at=expires_at,
                )
            except sqlite3.IntegrityError as exc:
                raise AppError("INV-3001", "5 分钟内存在同主体同额任务，请确认是否重复开票", doc_ref="§3.2.1") from exc

        return self.sm.advance(
            task["task_id"],
            "PARSED",
            event="redeem_org",
            by=redeemed_by,
            patch={
                "org_id": ticket["org_id"],
                "org_bound_at": now,
                "org_source": ticket["source"],
                "seller_name": org["seller_name"],
                "seller_tax_no": org["seller_tax_no"],
                "lock_key": lock_key,
                "lock_owner": lock_owner,
                "lock_expires_at": expires_at,
                "org_pending": None,
            },
            within=bind,
        )

    # --- 3. 试算 / 草稿 / 待确认 ---------------------------------------------

    def quote(self, task_id: str) -> dict[str, Any]:
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
        result = self.lemon.quote(
            {
                "org_id": task["org_id"],
                "seller_tax_no": task["seller_tax_no"],
                "buyer_name": task["buyer_name"],
                "buyer_tax_no": task["buyer_tax_no"],
                "invoice_type": task["invoice_type"],
                "items": task["items"],
                "amount_total": task["amount_total"],
                "tax_total": task["tax_total"],
                "amount_with_tax": task["amount_with_tax"],
            }
        )
        return self.sm.advance(
            task_id,
            "QUOTED",
            event="quote",
            by="system",
            patch={"quote_id": result.quote_id, "quote_result": dict(result.payload)},
        )

    def draft(self, task_id: str) -> dict[str, Any]:
        """生成草稿（预览 + 柠檬云任务文件）。

        闸门：只有 ``QUOTED`` 可以生成草稿；已 ``DRAFTED`` 直接返回（幂等，不再调 CLI）。
        ``lemon.mode=stub`` 时走桩（``STUB-D-…``，不落任何文件），行为与接线真 draft 之前一致；
        ``mode=real`` 时由启动装配注入的真 CLI 适配器产出 ``task_file``。

        失败处理（**状态不迁移**，任务留在 ``QUOTED`` 等改口径/重试）：
        契约 v1 只允许 ``QUOTED → DRAFTED / CANCELLED``，没有 ``QUOTED → NEED_CLARIFY``，
        所以"参数不全"用 ``last_error_code`` + ``draft_result`` 表达，不硬造非法迁移。

        - ``INVALID_ARGUMENT`` / ``BUYER_NOT_FOUND``：确定失败，``detail.retryable=False``；
        - ``RATE_LIMITED`` / ``CLI_FAILURE``：环境故障，可以原样重试。
        """
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
        state = task["state"]
        if state == "DRAFTED":
            return task                       # 幂等：同一任务不重复生成第二份
        if state != "QUOTED":
            raise AppError(
                "DRAFT_STATE_INVALID",
                f"任务当前状态 {state}，不允许生成草稿（只允许 QUOTED）",
                doc_ref="§3.2.1",
            )

        request = self._draft_request(task)
        request_hash = _sha256(
            json.dumps(
                {
                    "org_id": request.org_id,
                    "seller_tax_no": request.seller_tax_no,
                    "buyer_name": request.buyer_name,
                    "buyer_tax_no": request.buyer_tax_no,
                    "invoice_type": request.invoice_type,
                    "items": list(request.items),
                    "amount_with_tax": request.amount_with_tax,
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        )
        cached = task.get("draft_result") or {}
        cached_file = str(cached.get("task_file") or "")
        if (
            cached.get("outcome") == "DRAFTED"
            and cached.get("request_hash") == request_hash
            and cached_file
            and Path(cached_file).is_file()
        ):
            # 同一任务、同一槽位、任务文件还在：直接复用，绝不生成第二份
            return self.sm.advance(
                task_id, "DRAFTED", event="draft", by="system", patch={"draft_ref": cached_file}
            )

        port = self.draft_port if self.draft_port is not None else self.lemon
        try:
            result = port.draft(request)
        except Exception as exc:              # noqa: BLE001 - 适配层异常按 CLI 故障处理
            result = DraftResult(
                outcome="CLI_FAILURE",
                retryable=True,
                error_code="LM-DADPT",
                message=f"草稿适配器异常：{type(exc).__name__}",
                raw={"stage": "adapter", "exception": type(exc).__name__},
            )

        draft_result = redact(
            {
                "outcome": result.outcome,
                "retryable": result.retryable,
                "error_code": result.error_code,
                "message": result.message,
                "validation_passed": result.validation_passed,
                "validation_errors": list(result.validation_errors),
                "task_status": str(result.raw.get("task_status") or ""),
                "request_hash": request_hash,
                # 只存路径与摘要：任务文件正文含税号/金额，属本机敏感数据
                "task_file": result.task_file,
                "provider": {"exit_code": result.exit_code, "timed_out": result.timed_out},
                "preview": dict(result.preview_summary),
                "generated_at": self._now(),
            }
        )

        if result.outcome == "DRAFTED":
            return self.sm.advance(
                task_id,
                "DRAFTED",
                event="draft",
                by="system",
                patch={
                    "draft_ref": result.draft_ref or result.task_file,
                    "draft_result": draft_result,
                    "last_error_code": None,
                },
            )

        error_code = result.error_code or "LM-DUNKNOWN"
        if not result.retryable:
            # 参数不全 / 购方不存在：改口径之前重试多少次都一样，退回澄清（QUOTED → NEED_CLARIFY）。
            # 环境类故障（RATE_LIMITED / CLI_FAILURE）仍然是「状态不变、可原样重试」。
            question = self._clarify_text(task, result)
            self.sm.advance(
                task_id,
                "NEED_CLARIFY",
                event="draft_clarify",
                by="system",
                reason="draft_incomplete:" + str(result.error_code or "unknown"),
                patch={
                    "last_error_code": error_code,
                    "draft_result": draft_result,
                    "draft_ref": None,
                },
            )
            raise AppError(
                error_code,
                question,
                doc_ref="§2.3",
                detail={
                    "retryable": False,
                    "outcome": result.outcome,
                    "state": "NEED_CLARIFY",
                    "fields": self._clarify_fields(result),
                },
            )

        self.sm.note(
            task_id,
            patch={"last_error_code": error_code, "draft_result": draft_result},
            actor="system",
            action="draft.failed",
            outcome="error",
            error_code=error_code,
            detail={
                "state": state,
                "outcome": result.outcome,
                "retryable": result.retryable,
                "validation_error_count": len(result.validation_errors),
            },
        )
        raise AppError(
            error_code,
            result.message or "草稿生成失败",
            doc_ref="§2.3",
            detail={"retryable": result.retryable, "outcome": result.outcome},
        )

    @staticmethod
    def _clarify_fields(result: DraftResult) -> list[str]:
        """把草稿失败落到「要用户补哪几项」，避免群里只说一句「失败了」。"""
        if result.outcome == "BUYER_NOT_FOUND":
            return ["buyer_name", "buyer_tax_no"]
        fields = [str(item) for item in (result.validation_errors or ()) if str(item)]
        return fields or ["buyer_name", "buyer_tax_no", "amount_with_tax", "items"]

    def clarify_hint(self, task: Mapping[str, Any]) -> str:
        """已退回澄清的任务，给群里/看板的一句人话（从 ``draft_result`` 还原原因）。"""
        draft = dict(task.get("draft_result") or {})
        return self._clarify_text(
            task,
            DraftResult(
                outcome=str(draft.get("outcome") or ""),
                retryable=bool(draft.get("retryable")),
                error_code=str(draft.get("error_code") or task.get("last_error_code") or ""),
                message=str(draft.get("message") or ""),
            ),
        )

    def _clarify_text(self, task: Mapping[str, Any], result: DraftResult) -> str:
        """群里能直接念的一句人话（不带 CLI 原始报文细节）。"""
        tail = str(task["task_id"])[-6:]
        if result.outcome == "BUYER_NOT_FOUND":
            return (
                f"柠檬云里查不到这个购方（{mask_name(str(task.get('buyer_name') or ''))}），"
                f"任务号末 6 位 {tail} 已退回待补充：请确认购方名称和税号，"
                "或在柠檬云客户里先建好这家，再重新发一句开票指令。"
            )
        detail = str(result.message or "").strip()
        suffix = f"（{detail[:80]}）" if detail else ""
        return (
            f"这张票的开票要素不全或有误{suffix}，任务号末 6 位 {tail} 已退回待补充。"
            "请把购方名称、税号、金额和品名一次说清楚，再重新发一句开票指令。"
        )

    def _draft_request(self, task: Mapping[str, Any]) -> DraftRequest:
        """槽位 → 草稿入参。入参文件按 task_id 固定命名，重复生成只覆盖同一份。"""
        workspace = str(getattr(self.settings.lemon, "workspace_dir", "") or "").strip()
        base = Path(workspace) if workspace else (self.settings.archive_path / "lemon-workspace")
        return DraftRequest(
            task_id=str(task["task_id"]),
            org_id=str(task.get("org_id") or ""),
            seller_tax_no=str(task.get("seller_tax_no") or ""),
            buyer_name=str(task.get("buyer_name") or ""),
            buyer_tax_no=str(task.get("buyer_tax_no") or ""),
            invoice_type=str(task.get("invoice_type") or ""),
            items=tuple(task.get("items") or ()),
            amount_with_tax=int(task.get("amount_with_tax") or 0),
            input_path=base / f"draft-input-{task['task_id']}.json",
        )

    def request_confirm(self, task_id: str) -> tuple[dict[str, Any], Reply]:
        task = self.sm.advance(task_id, "AWAIT_CONFIRM", event="await_confirm", by="system")
        draft = task.get("draft_result") or {}
        if draft.get("task_file"):
            preview = "票样已生成"
        elif draft.get("validation_passed"):
            preview = "票样为桩，未生成任务文件"
        else:
            preview = "票样待补"
        text = (
            f"待确认：{mask_name(task['buyer_name'])}｜{yuan(task['amount_with_tax'])}"
            f"｜单号尾号 {task['task_id'][-6:]}｜{preview}。"
            f"请在群里由发起人回复「{CONFIRM_TOKEN}」，再回复一次以最终提交；不确认将超时失效。"
        )
        return task, Reply(text=text, task_id=task_id)

    # --- 3.5 真提交开票（不可逆；三重闸门缺一不可）----------------------------

    def confirm_invoice(
        self,
        task_id: str,
        *,
        confirmer: str,
        confirmation: str,
        retry: bool = False,
    ) -> tuple[dict[str, Any], Reply]:
        """提交开票。

        三重闸门（任意一道不满足都直接拒绝，且不触碰柠檬云）：

        1. 配置闸门 ``lemon.allow_confirm`` 必须显式为 true（默认 false）；
        2. 状态与确认闸门：任务必须停在 ``AWAIT_CONFIRM``，由授权确认人给出明确口令
           「确认开票」（``retry=True`` 时额外允许 ``FAILED_RETRYABLE`` / ``WAIT_AUTH``，
           但 ``UNKNOWN`` 永远不在此列）；
        3. 幂等锁闸门：同 ``lock_key`` 不能已有成功/未落定的其他任务，锁被他人持有时拒绝；
           本任务锁过期则续期（确认可能晚于兑换 5 分钟）。

        通过后：先落 ``SUBMITTING`` 再调用 CLI；结果只可能是
        ``SUCCEEDED`` / ``FAILED_RETRYABLE`` / ``UNKNOWN``（``NEED_AUTH`` 归入
        ``FAILED_RETRYABLE``，因为契约禁止 ``SUBMITTING → WAIT_AUTH``）。
        """
        if not self.settings.lemon.allow_confirm:
            raise AppError(
                "CONFIRM_DISABLED",
                "真提交开票未开启：config.lemon.allow_confirm=false（默认）。"
                "本调用未触碰柠檬云，也未改变任务状态",
                doc_ref="§3.4",
            )
        if (confirmation or "").strip() != CONFIRM_TOKEN:
            raise AppError(
                "CONFIRM_TOKEN_MISMATCH",
                f"缺少明确确认口令「{CONFIRM_TOKEN}」；不接受默认确认、模糊确认或模型代确认",
                doc_ref="§2.6",
            )
        if confirmer not in self.settings.authorized_confirmer_ids:
            raise AppError(
                "CONFIRM_NOT_AUTHORIZED",
                f"{confirmer!r} 不在授权确认人名单内",
                doc_ref="§2.6",
            )
        if self.submit is None:
            raise AppError("CONFIRM_NO_PORT", "未装配提交适配器（ConfirmPort）", doc_ref="§2.3")

        now = self._now()
        with self.db.transaction() as tx:
            gate = self._gate(tx)
            if gate is not None:
                raise gate
            task = self.tasks.load(tx, task_id)
            state = task["state"]
            allowed = {"AWAIT_CONFIRM"} | (set(CONFIRM_RETRY_STATES) if retry else set())
            if state not in allowed:
                raise AppError(
                    "CONFIRM_STATE_INVALID",
                    f"任务当前状态 {state}，不允许提交开票（允许：{'、'.join(sorted(allowed))}）",
                    doc_ref="§3.2.1",
                )
            if state in CONFIRM_RETRY_STATES:
                previous = task.get("submit_result") or {}
                if previous.get("submitted") is True and previous.get("outcome") == "UNKNOWN":
                    raise AppError(
                        "CONFIRM_UNKNOWN_NO_RETRY",
                        "上一次提交结果未确定（UNKNOWN）：禁止重试，必须先人工对账落定",
                        doc_ref="§3.2.1",
                    )
            if int(task.get("attempt") or 0) >= int(task.get("max_attempt") or 3):
                raise AppError(
                    "CONFIRM_ATTEMPT_EXHAUSTED",
                    f"提交次数已达上限 {task.get('max_attempt')}，只能人工对账",
                    doc_ref="§3.2.1",
                )

            lock_key = str(task.get("lock_key") or "")
            if not lock_key:
                raise AppError(
                    "CONFIRM_LOCK_MISSING",
                    "任务没有防重复锁键（主体未绑定或未经点选兑换），禁止提交",
                    doc_ref="§3.2.1",
                )
            succeeded = self.tasks.successful_by_lock(tx, lock_key)
            if succeeded is not None and succeeded["task_id"] != task_id:
                raise AppError(
                    "CONFIRM_DUPLICATE_SUCCEEDED",
                    f"同锁键任务 {succeeded['task_id']} 已成功开票，禁止重复提交",
                    doc_ref="§3.2.1",
                )
            blocking = self.tasks.blocking_by_lock(tx, lock_key=lock_key, exclude_task_id=task_id)
            if blocking is not None:
                raise AppError(
                    "CONFIRM_LOCK_HELD",
                    f"同锁键任务 {blocking['task_id']} 正处于 {blocking['state']}，"
                    "存在重复开票风险，拒绝提交",
                    doc_ref="§3.2.1",
                )
            active = self.tasks.active_lock(tx, lock_key, now)
            if active is not None and active["task_id"] != task_id:
                raise AppError(
                    "CONFIRM_LOCK_HELD",
                    "5 分钟防重复锁被其他任务持有，拒绝提交",
                    doc_ref="§3.2.1",
                )

            task_file = str(task.get("remote_task_file") or task.get("draft_ref") or "").strip()
            if not task_file or not Path(task_file).is_file():
                raise AppError(
                    "CONFIRM_NO_TASK_FILE",
                    "缺少可复用的柠檬云任务文件（draft 尚未产出真实 task_file）。"
                    "本次未提交、状态未变；请先完成真实 draft，再确认开票",
                    doc_ref="§2.3",
                )
            envelope = self.tasks.envelope_of(tx, task_id)

        # 登录态闸门（M4 才装配；现在通常为 None）：不可用就挂 WAIT_AUTH，不提交
        if self.auth is not None and state == "AWAIT_CONFIRM":
            try:
                snapshot = dict(self.auth.snapshot())
            except Exception:                      # noqa: BLE001 - 登录态取不到就当不可用
                snapshot = {}
            if snapshot.get("state") != "VALID":
                return self._enter_wait_auth(task, confirmer, snapshot)

        attempt = int(task.get("attempt") or 0) + 1
        expires_at = iso(plus(self.clock.now(), minutes=CONFIRM_LOCK_MINUTES))
        started_at = now
        lock_owner = f"chat={envelope['chat_id']} user={envelope['initiator_user_id']}"

        def renew_lock(tx: sqlite3.Connection) -> None:
            if active is None:
                self.tasks.acquire_lock(
                    tx,
                    lock_key=lock_key,
                    task_id=task_id,
                    corpid=envelope["corpid"],
                    org_id=str(task["org_id"]),
                    lock_owner=lock_owner,
                    acquired_at=now,
                    expires_at=expires_at,
                )
            else:
                self.tasks.renew_lock(
                    tx, lock_key=lock_key, task_id=task_id, expires_at=expires_at
                )
            self.ledger.audit(
                tx,
                at=now,
                actor=confirmer,
                action="confirm.submit",
                outcome="ok",
                trace_id=task["trace_id"],
                task_id=task_id,
                event_id=task["event_id"],
                corpid=envelope["corpid"],
                chat_id=envelope["chat_id"],
                user_id=envelope["initiator_user_id"],
                lane="transaction",
                object_type="invoice_task",
                object_id=task_id,
                detail={
                    "attempt": attempt,
                    "task_file_tail": Path(task_file).name[-32:],
                    "lock_key": lock_key[:12],
                },
            )

        # 先写 SUBMITTING 并落库，再调用 CLI：任何进程崩溃都留下「可能已提交」的痕迹
        self.sm.advance(
            task_id,
            "SUBMITTING",
            event="confirm",
            by=confirmer,
            reason="confirmed",
            patch={
                "submitted_at": started_at,
                "attempt": attempt,
                "confirmed_by": confirmer,
                "confirmed_at": started_at,
                "remote_task_file": task_file,
                "lock_expires_at": expires_at,
                "last_error_code": None,
                "suspend": None,                       # 从 WAIT_AUTH 恢复时清掉挂起窗口
                "submit_result": {
                    "outcome": "SUBMITTING",
                    "submitted": True,
                    "attempt": attempt,
                    "started_at": started_at,
                },
            },
            within=renew_lock,
        )

        request = ConfirmRequest(
            task_id=task_id,
            task_file=task_file,
            seller_name=str(task.get("seller_name") or ""),
            seller_tax_no=str(task.get("seller_tax_no") or ""),
            buyer_name=str(task.get("buyer_name") or ""),
            buyer_tax_no=str(task.get("buyer_tax_no") or ""),
            invoice_type=str(task.get("invoice_type") or ""),
            amount_with_tax=int(task.get("amount_with_tax") or 0),
            items=tuple(task.get("items") or ()),
            attempt=attempt,
            download_dir=self.settings.archive_path / "invoice-files",
        )
        try:
            result = self.submit.confirm(request)
        except Exception as exc:                   # noqa: BLE001 - 适配层异常=结果不确定
            result = ConfirmResult(
                outcome="UNKNOWN",
                submitted=True,
                error_code="LM-ADAPTER",
                message=f"提交适配器异常：{type(exc).__name__}：{redact(str(exc))}",
                raw={"stage": "adapter", "exception": type(exc).__name__},
            )

        return self._apply_confirm_result(
            task_id=task_id, result=result, attempt=attempt, confirmer=confirmer, started_at=started_at
        )

    def _enter_wait_auth(
        self, task: Mapping[str, Any], confirmer: str, snapshot: Mapping[str, Any]
    ) -> tuple[dict[str, Any], Reply]:
        now = self._now()
        updated = self.sm.advance(
            task["task_id"],
            "WAIT_AUTH",
            event="need_auth",
            by=confirmer,
            reason="auth_not_valid",
            patch={
                "last_error_code": "LM-AUTH",
                "suspend": {
                    "reason": "WAIT_AUTH",
                    "since": now,
                    "resume_deadline": iso(plus(self.clock.now(), minutes=WAIT_AUTH_MINUTES)),
                    "attempts": 0,
                },
                "submit_result": {
                    "outcome": "NEED_AUTH",
                    "submitted": False,
                    "finished_at": now,
                    "error_code": "LM-AUTH",
                    "message": f"税局登录态不可用（{snapshot.get('state') or 'unknown'}），未提交",
                },
            },
        )
        return updated, Reply(
            text="税局登录态不可用，本次未提交开票。请重新登录/扫码后再确认；系统不会自动重试。",
            task_id=task["task_id"],
        )

    def _apply_confirm_result(
        self,
        *,
        task_id: str,
        result: ConfirmResult,
        attempt: int,
        confirmer: str,
        started_at: str,
    ) -> tuple[dict[str, Any], Reply]:
        now = self._now()
        pdf_rel = self._archive_relative(result.pdf_path)
        ofd_rel = self._archive_relative(result.ofd_path)
        submit_result = redact(
            {
                "outcome": result.outcome,
                "submitted": result.submitted,
                "attempt": attempt,
                "started_at": started_at,
                "finished_at": now,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "error_code": result.error_code,
                "message": result.message,
                "invoice_no": result.invoice_no,
                "invoice_date": result.invoice_date,
                "artifacts": {
                    "pdf": pdf_rel,
                    "ofd": ofd_rel,
                    "pdf_sha256": result.pdf_sha256,
                    "missing": list(result.missing_fields),
                    "local_pdf": result.pdf_path,
                    "local_ofd": result.ofd_path,
                },
                "provider_raw": dict(result.raw),
            }
        )

        if result.outcome == "SUCCEEDED":
            to_state = "SUCCEEDED"
            patch: dict[str, Any] = {
                "invoice_no": result.invoice_no,
                "invoice_date": result.invoice_date,
                "submit_result": submit_result,
                "last_error_code": result.error_code or None,
                "tax_bureau_code": str(result.raw.get("result_code") or ""),
                "tax_bureau_msg": str(result.message or "")[:200],
            }
            # 产物未落地时不要写空串：契约对 pdf_sha256 有 64 位十六进制格式约束，
            # 且"已开票但文件没下下来"是合法状态（回群里提示人工下载即可）。
            if pdf_rel:
                patch["pdf_path"] = pdf_rel
            if ofd_rel:
                patch["ofd_path"] = ofd_rel
            if result.pdf_sha256:
                patch["pdf_sha256"] = result.pdf_sha256
            outcome_audit = "ok"
        elif result.outcome == "UNKNOWN":
            to_state = "UNKNOWN"
            patch = {
                "last_error_code": result.error_code or "LM-UNKNOWN",
                "submit_result": submit_result,
            }
            outcome_audit = "error"
        elif result.outcome == "NEED_AUTH":
            # 契约：SUBMITTING 不能进 WAIT_AUTH（WAIT_AUTH 必须在提交前）。登录失效=确定未开票，
            # 落 FAILED_RETRYABLE，等重新登录后由人显式重试。
            to_state = "FAILED_RETRYABLE"
            patch = {"last_error_code": "LM-AUTH", "submit_result": submit_result}
            outcome_audit = "error"
        else:
            to_state = "FAILED_RETRYABLE"
            patch = {
                "last_error_code": result.error_code or "LM-FAILED",
                "submit_result": submit_result,
            }
            outcome_audit = "error"

        updated = self.sm.advance(
            task_id,
            to_state,
            event="confirm_result",
            by="system",
            reason=result.outcome,
            patch=patch,
        )
        with self.db.transaction() as tx:
            self.ledger.audit(
                tx,
                at=now,
                actor=confirmer,
                action="confirm.result",
                outcome=outcome_audit,
                error_code=result.error_code or None,
                trace_id=updated.get("trace_id"),
                task_id=task_id,
                event_id=updated.get("event_id"),
                corpid=updated.get("corpid"),
                chat_id=updated.get("chat_id"),
                user_id=updated.get("initiator_user_id"),
                lane="transaction",
                object_type="invoice_task",
                object_id=task_id,
                detail={
                    "outcome": result.outcome,
                    "submitted": result.submitted,
                    "attempt": attempt,
                    "timed_out": result.timed_out,
                    "exit_code": result.exit_code,
                    "invoice_no": result.invoice_no,
                    "missing": list(result.missing_fields),
                },
            )
        return updated, self._confirm_reply(updated, result, pdf_rel)

    def ensure_archived(self, task_id: str, *, by: str = "system") -> dict[str, Any]:
        """投递前保证产物已归档（S3）：已归档直接返回，未归档且本地有文件就补一次。

        回传文件的前置条件是 ``archive_state=ARCHIVED``（与看板「重发 PDF」同一口径），
        所以「开票成功 → 回传 PDF」中间必须有这一步。存档失败不改开票结论：只写审计，
        ``archive_state`` 留在原值，调用方据此跳过投递，之后仍可 ``archive-task`` 补录重发。
        """
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
        if task.get("state") != "SUCCEEDED" or task.get("archive_state") == ARCHIVED:
            return task
        if self.archive is None:
            return task
        artifacts: dict[str, bytes] = {}
        for kind, key in (("pdf", "pdf_path"), ("ofd", "ofd_path")):
            rel = str(task.get(key) or "")
            if not rel:
                continue
            try:
                artifacts[kind] = (Path(self.settings.archive_path) / rel).read_bytes()
            except OSError:
                continue
        if "pdf" not in artifacts:
            # 没有 PDF 就没有可回传的东西，留给人工补录。
            return task
        try:
            self.archive.archive_task(task_id, artifacts, by=by)
        except (AppError, OSError) as exc:
            with self.db.transaction() as tx:
                self.ledger.audit(
                    tx,
                    at=self._now(),
                    actor=by,
                    action="archive.auto",
                    outcome="error",
                    error_code=str(getattr(exc, "code", "ARCHIVE_FAILED")),
                    trace_id=task.get("trace_id"),
                    task_id=task_id,
                    event_id=task.get("event_id"),
                    corpid=task.get("corpid"),
                    chat_id=task.get("chat_id"),
                    user_id=task.get("initiator_user_id"),
                    lane="system",
                    object_type="invoice_task",
                    object_id=task_id,
                    detail={"stage": "before_deliver", "error": type(exc).__name__},
                )
            return task
        with self.db.transaction() as tx:
            return self.tasks.load(tx, task_id)

    def _confirm_reply(self, task: Mapping[str, Any], result: ConfirmResult, pdf_rel: str) -> Reply:
        amount = yuan(int(task.get("amount_with_tax") or 0))
        if result.outcome == "SUCCEEDED":
            parts = [f"已开具：发票号 {result.invoice_no}"]
            if result.invoice_date:
                parts.append(f"开票日期 {result.invoice_date}")
            parts.append(amount)
            parts.append("PDF 已存档" if pdf_rel else "PDF 未落地，请到柠檬云/税局后台下载，切勿重复开票")
            note = "；" + result.message if result.message else ""
            return Reply(text="｜".join(parts) + note, task_id=task["task_id"])
        if result.outcome == "NEED_AUTH":
            return Reply(
                text="税局登录失效，本次未开票：请重新登录后再确认；系统不会自动重试。",
                task_id=task["task_id"],
            )
        if result.outcome == "FAILED_RETRYABLE":
            return Reply(
                text=(
                    f"提交未成功（{result.error_code or 'LM-FAILED'}）：{result.message}。"
                    "已确认未开票，可由授权人核对后显式重试；系统不会自动重试。"
                ),
                task_id=task["task_id"],
            )
        return Reply(
            text=(
                f"结果未确定（{result.error_code or 'LM-UNKNOWN'}）：已转入待人工核对（UNKNOWN），"
                "禁止再次提交。请按《首次真开票操作手册》到税局/柠檬云核对后再落定。"
            ),
            task_id=task["task_id"],
        )

    def _archive_relative(self, path: str) -> str:
        if not path:
            return ""
        try:
            return str(Path(path).resolve().relative_to(self.settings.archive_path.resolve()))
        except ValueError:
            return ""

    # --- 4. UNKNOWN 只能人工对账（骨架只提供入口，不做自动落定）----------------

    def mark_unknown(self, task_id: str, *, by: str, reason: str) -> dict[str, Any]:
        """把「提交中卡死」的任务手工转入 UNKNOWN（进程崩溃 / 断电后的唯一出口）。

        只允许 ``SUBMITTING → UNKNOWN``：这是契约允许的迁移，且 UNKNOWN 不是终态，
        后续必须用 ``resolve_unknown`` 带证据落定。绝不在这里自动重试。
        """
        now = self._now()
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
            if task["state"] != "SUBMITTING":
                raise AppError(
                    "MARK_UNKNOWN_STATE_INVALID",
                    f"只有 SUBMITTING 可以手工转 UNKNOWN，当前状态 {task['state']}",
                    doc_ref="§3.2.1",
                )
            previous = dict(task.get("submit_result") or {})
        merged = {
            **previous,
            "outcome": "UNKNOWN",
            "submitted": True,
            "finished_at": now,
            "error_code": "LM-MANUAL",
            "manual_reason": reason,
        }
        updated = self.sm.advance(
            task_id,
            "UNKNOWN",
            event="manual_unknown",
            by=by,
            reason="submit_stuck",
            evidence_ref=reason,
            patch={"last_error_code": "LM-MANUAL", "submit_result": merged},
        )
        with self.db.transaction() as tx:
            self.ledger.audit(
                tx,
                at=now,
                actor=by,
                action="confirm.mark_unknown",
                outcome="ok",
                trace_id=updated.get("trace_id"),
                task_id=task_id,
                event_id=updated.get("event_id"),
                lane="transaction",
                object_type="invoice_task",
                object_id=task_id,
                detail={"reason": redact(reason)},
            )
        return updated

    def resolve_unknown(
        self,
        task_id: str,
        *,
        conclusion: str,
        by: str,
        evidence: str,
        invoice_no: str = "",
        invoice_date: str = "",
        pdf_path: str = "",
        ofd_path: str = "",
    ) -> dict[str, Any]:
        if conclusion not in ("SUCCEEDED", "FAILED_FINAL"):
            raise AppError("UNKNOWN_MANUAL_ONLY", "UNKNOWN 只能由人工对账落 SUCCEEDED / FAILED_FINAL", doc_ref="§3.2.1")
        now = self._now()
        patch: dict[str, Any] = {
            "reconcile": {"by": by, "at": now, "evidence": evidence, "conclusion": conclusion}
        }
        # 对账为「已开票」时补齐发票要素；不提供就保持空，绝不编造
        if conclusion == "SUCCEEDED":
            if invoice_no:
                patch["invoice_no"] = invoice_no
            if invoice_date:
                patch["invoice_date"] = invoice_date
            if pdf_path:
                patch["pdf_path"] = pdf_path
            if ofd_path:
                patch["ofd_path"] = ofd_path
        return self.sm.advance(
            task_id,
            conclusion,
            event="manual_reconcile",
            by=by,
            reason="manual_reconcile",
            evidence_ref=evidence,
            patch=patch,
        )

    # --- 5. 成功后存档（S3）--------------------------------------------------

    def archive_artifacts(self, task_id: str, artifacts: Mapping[str, bytes], *, by: str = "system"):
        """开票成功后的产物落盘入口（PDF/OFD/XML → 本地归档，按年布局）。

        只接受 ``SUCCEEDED`` 任务；落盘口径与单向状态机由 ``ArchiveService`` 负责。
        """
        if self.archive is None:
            raise AppError("ARCHIVE_UNAVAILABLE", "未装配存档服务", doc_ref="§4.2.5")
        return self.archive.archive_task(task_id, artifacts, by=by)

    # --- 辅助 ---------------------------------------------------------------

    def _gate(self, tx: sqlite3.Connection) -> AppError | None:
        """开单闸门：接单开关 / 冻结重发开关（回退与恢复都用这两个开关，§4.2.4③）。"""
        if self.health.flag(tx, "accept_new_orders", "0") != "1":
            return AppError(
                "ARCH-4002",
                "接单开关已关闭（磁盘/备份/完整性闸门未通过），只允许查询与对账",
                doc_ref="§2.2 验收 8",
            )
        if self.health.flag(tx, "freeze_resend", "0") == "1":
            return AppError(
                "ARCH-4005",
                "恢复后冻结重发窗口内：新请求一律转人工核对队列，不直接进主链路",
                doc_ref="§4.2.4③",
            )
        return None

    def state_of(self, task_id: str) -> str:
        with self.db.transaction() as tx:
            return self.tasks.load(tx, task_id)["state"]

    def task(self, task_id: str) -> dict[str, Any]:
        with self.db.transaction() as tx:
            return self.tasks.load(tx, task_id)
