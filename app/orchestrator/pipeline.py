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
from typing import Any, Mapping

from contracts.validator import (
    ContractValidationError,
    compute_lock_key,
    validate_ticket_redeem,
)

from app.clock import Clock, iso, parse_iso, plus
from app.domain.state_machine import StateMachine
from app.errors import AppError
from app.gateway.reply import Reply
from app.orchestrator.money import split_amount, yuan
from app.orchestrator.org_binding import OrgResolution, OrgResolver
from app.orchestrator.ports import LemonPort
from app.orchestrator.slots import InvoiceExtraction
from app.storage.db import Database
from app.storage.repo_binding import ChatBindingRepo
from app.storage.repo_health import HealthRepo
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_org import OrgRepo
from app.storage.repo_task import TaskRepo
from app.storage.repo_ticket import TicketRepo

ORG_PENDING_MINUTES = 30
TICKET_TTL_SECONDS = 300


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
        with self.db.transaction() as tx:
            task = self.tasks.load(tx, task_id)
        draft_ref = self.lemon.draft(
            {
                "quote_id": task["quote_id"],
                "org_id": task["org_id"],
                "buyer_name": task["buyer_name"],
                "buyer_tax_no": task["buyer_tax_no"],
                "items": task["items"],
                "amount_with_tax": task["amount_with_tax"],
            }
        )
        return self.sm.advance(
            task_id, "DRAFTED", event="draft", by="system", patch={"draft_ref": draft_ref}
        )

    def request_confirm(self, task_id: str) -> tuple[dict[str, Any], Reply]:
        task = self.sm.advance(task_id, "AWAIT_CONFIRM", event="await_confirm", by="system")
        text = (
            f"待确认：{mask_name(task['buyer_name'])}｜{yuan(task['amount_with_tax'])}"
            f"｜单号尾号 {task['task_id'][-6:]}。"
            "请由授权确认人回复「确认」；不确认将超时失效。"
        )
        return task, Reply(text=text, task_id=task_id)

    # --- 4. UNKNOWN 只能人工对账（骨架只提供入口，不做自动落定）----------------

    def resolve_unknown(
        self,
        task_id: str,
        *,
        conclusion: str,
        by: str,
        evidence: str,
    ) -> dict[str, Any]:
        if conclusion not in ("SUCCEEDED", "FAILED_FINAL"):
            raise AppError("UNKNOWN_MANUAL_ONLY", "UNKNOWN 只能由人工对账落 SUCCEEDED / FAILED_FINAL", doc_ref="§3.2.1")
        now = self._now()
        return self.sm.advance(
            task_id,
            conclusion,
            event="manual_reconcile",
            by=by,
            reason="manual_reconcile",
            evidence_ref=evidence,
            patch={"reconcile": {"by": by, "at": now, "evidence": evidence, "conclusion": conclusion}},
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
