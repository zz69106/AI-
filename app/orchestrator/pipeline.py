"""M2 开票业务层骨架：一条消息 → 一个任务 → 主体绑定 → 试算 → 草稿 → 待确认。

骨架只把**主链路骨架**接通，并把每个"业务判断"留成独立方法，方便 M2 按状态机逐段补齐：

``start`` → ``issue_ticket`` → ``redeem_ticket`` → ``quote`` → ``draft`` → ``request_confirm``

刻意没做（属 M2 正式实现，见骨架方案 §7）：
- 真实意图解析（模型 + 脱敏）；这里的 ``parse_command_stub`` 只是正则占位；
- 澄清分支 ``NEED_CLARIFY``、确认/撤回、``WAIT_AUTH``、``SUBMITTING`` 与 ``UNKNOWN`` 的落定；
- 日累计限额、票据产物落盘与分发。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

from contracts.validator import (
    ContractValidationError,
    compute_lock_key,
    validate_ticket_redeem,
)

from app.clock import Clock, iso, plus
from app.domain.state_machine import StateMachine
from app.errors import AppError
from app.gateway.reply import Reply
from app.orchestrator.ports import LemonPort
from app.storage.db import Database
from app.storage.repo_health import HealthRepo
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_org import OrgRepo
from app.storage.repo_task import TaskRepo
from app.storage.repo_ticket import TicketRepo

ORG_PENDING_MINUTES = 30
TICKET_TTL_SECONDS = 300
TAX_RATE = Decimal("0.06")

_BUYER_RE = re.compile(r"(?:给|为)\s*([^\s，,、（(]+)")
_TAX_NO_RE = re.compile(r"[0-9A-Z]{15,20}")
_AMOUNT_RE = re.compile(r"([0-9]+(?:\.[0-9]{1,2})?)\s*元")


@dataclass(frozen=True)
class Slots:
    buyer_name: str
    buyer_tax_no: str
    amount_with_tax: int
    invoice_type: str
    raw_command: str


def parse_command_stub(text: str) -> Slots | None:
    """正则占位解析（**不是** M2 的最终实现，只为把骨架跑通）。"""
    buyer_match = _BUYER_RE.search(text)
    tax_match = _TAX_NO_RE.search(text)
    amount_match = _AMOUNT_RE.search(text)
    if not (buyer_match and tax_match and amount_match):
        return None
    amount = int((Decimal(amount_match.group(1)) * 100).to_integral_value(rounding="ROUND_HALF_UP"))
    invoice_type = "数电专票" if "专票" in text else "数电普票"
    return Slots(
        buyer_name=buyer_match.group(1).strip(),
        buyer_tax_no=tax_match.group(0),
        amount_with_tax=amount,
        invoice_type=invoice_type,
        raw_command=text,
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def yuan(cents: int) -> str:
    return f"{Decimal(cents) / 100:.2f} 元"


def mask_name(name: str) -> str:
    if len(name) <= 2:
        return name[:1] + "*"
    return name[:2] + "*" * (len(name) - 3) + name[-1]


def split_amount(amount_with_tax: int, rate: Decimal) -> tuple[int, int]:
    """价税合计 → (不含税, 税额)，按 round-half-up 归到分，整数运算不碰浮点。"""
    numerator = amount_with_tax * int(rate * 100)
    denominator = 100 + int(rate * 100)
    tax = (numerator + denominator // 2) // denominator
    return amount_with_tax - tax, tax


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

    def _now(self) -> str:
        return iso(self.clock.now())

    # --- 1. 接收 → 任务（NEED_ORG）-------------------------------------------

    def start(self, event: Mapping[str, Any]) -> dict[str, Any]:
        with self.db.transaction() as tx:
            gate = self._gate(tx)
        if gate is not None:
            raise gate
        slots = parse_command_stub(event.get("text") or "")
        if slots is None:
            raise AppError("ORC-001", "槽位缺失：需要「买方名称 + 税号 + 金额」", doc_ref="§3.5")
        if slots.amount_with_tax > self.settings.max_amount_per_invoice:
            raise AppError(
                "INV-2002",
                f"单笔金额 {yuan(slots.amount_with_tax)} 超过上限 {yuan(self.settings.max_amount_per_invoice)}",
                doc_ref="§3.5",
            )

        now = self._now()
        net, tax = split_amount(slots.amount_with_tax, TAX_RATE)
        items = [
            {
                "line_no": 1,
                "name": "服务费",
                "unit": "项",
                "qty": 1,
                "unit_price": net,
                "tax_rate": float(TAX_RATE),
                "amount": net,
                "tax_amount": tax,
            }
        ]
        document = {
            "schema_version": "invoice_task/1",
            "task_id": str(uuid.uuid4()),
            "trace_id": event["trace_id"],
            "event_id": event["event_id"],
            "tenant_id": self.settings.tenant_id,
            "org_id": None,
            "seller_name": "",
            "seller_tax_no": "",
            "invoice_type": slots.invoice_type,
            "buyer_name": slots.buyer_name,
            "buyer_tax_no": slots.buyer_tax_no,
            "buyer_source": "manual",
            "items": items,
            "amount_total": net,
            "tax_total": tax,
            "amount_with_tax": slots.amount_with_tax,
            "raw_command": slots.raw_command,
            "parsed_by": "rule",
            "redact_applied": True,
            "state": "NEED_ORG",
            "state_history": [],
            "org_pending": {"since": now, "expire_at": iso(plus(self.clock.now(), minutes=ORG_PENDING_MINUTES))},
            "degraded": False,
            "confirm_mode": self.settings.confirm_mode,
            "attempt": 0,
            "max_attempt": 3,
            "model_input_hash": _sha256("rule-parse:" + (event.get("text") or "")),
            "model_output_hash": _sha256(json.dumps(items, ensure_ascii=False, sort_keys=True)),
            "tool_calls": [],
            "archive_state": "PENDING",
            "created_at": now,
            "updated_at": now,
            "terminal_at": None,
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
            org = self.orgs.get(tx, self.settings.tenant_id, org_id)
            if org is None:
                raise AppError("INV-2004", f"主体 {org_id} 不在本机构清单内", doc_ref="§2.6")
            if task["state"] != "NEED_ORG":
                raise AppError(
                    "INV-2003", f"任务 {task_id} 当前状态 {task['state']}，不允许出点选凭证", doc_ref="§3.7"
                )
            ticket = {
                "schema_version": "org_select_ticket/1",
                "ticket_id": base64.urlsafe_b64encode(secrets.token_bytes(24)).decode().rstrip("="),
                "user_id": user_id or task["initiator_user_id"],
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
        lock_owner = f"chat={envelope['chat_id']} user={envelope['initiator_user_id']}"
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
