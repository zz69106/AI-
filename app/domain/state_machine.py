"""状态机骨架（§3.2.1）：状态迁移的唯一写入口。

三层强制，缺一层都算没做到：

1. **契约层**：``validate_task_transition`` + ``validate(updated, previous=old)``
   ——终态不可互转、``UNKNOWN`` 只能人工对账、``org_id`` 不可变、终态列级可写；
2. **库层**：``invoice_task.state`` 只能由"已登记的 pending 迁移"驱动，
   绕过本模块直接 UPDATE 会被触发器 ``trg_task_state_guard`` 打断；
3. **实现层**：主体绑定后 ``seller_*`` 必须有值（契约未写，见 ``states.py`` 注释）。

``UNKNOWN`` 不是终态而是"未落定"：本模块只允许 ``UNKNOWN → SUCCEEDED / FAILED_FINAL``，
且必须带 ``reconcile{by, at, evidence}``（由契约校验兜底，这里不重复实现）。
"""

from __future__ import annotations

import copy
import sqlite3
from typing import Any, Callable, Mapping, Sequence

from contracts.validator import ContractValidationError, validate, validate_task_transition

from app.clock import Clock, iso
from app.errors import AppError
from app.domain.states import POST_ORG_STATES, TERMINAL_STATES
from app.storage.db import Database
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_task import TaskRepo


def _as_app_error(exc: ContractValidationError) -> AppError:
    if exc.error_codes:
        code = exc.error_codes[0]
    elif exc.issues:
        code = exc.issues[0].rule
    else:
        code = "CONTRACT"
    return AppError(code, str(exc), doc_ref="§3.2.1")


class StateMachine:
    def __init__(self, db: Database, tasks: TaskRepo, ledger: LedgerRepo, clock: Clock) -> None:
        self.db = db
        self.tasks = tasks
        self.ledger = ledger
        self.clock = clock

    # --- 建单 ---------------------------------------------------------------

    def create(
        self,
        document: Mapping[str, Any],
        envelope: Mapping[str, Any],
        *,
        steps: Sequence[tuple],
    ) -> dict[str, Any]:
        """``steps``：``[(state, event, by[, reason]), ...]``，第一条必须是 ``RECEIVED``。

        一次性把「收到 → 解析 → 主体待定」落库，避免出现半成品行；
        最终 ``state`` 取最后一步，历史与 ``state_transition`` 同步。
        """
        if not steps or steps[0][0] != "RECEIVED":
            raise ValueError("建单第一步必须是 RECEIVED")
        now = iso(self.clock.now())
        history = []
        for step in steps:
            entry: dict[str, Any] = {"state": step[0], "at": now, "by": step[2]}
            if len(step) > 3 and step[3]:
                entry["reason"] = step[3]
            history.append(entry)
        doc = {
            **document,
            "state": steps[-1][0],
            "state_history": history,
            "created_at": document.get("created_at", now),
            "updated_at": now,
            "terminal_at": None,
        }
        try:
            validate(doc)
        except ContractValidationError as exc:
            raise _as_app_error(exc) from exc
        self._invariants(doc)

        with self.db.transaction() as tx:
            self.tasks.create(tx, doc, envelope)
            previous: str | None = None
            for seq, step in enumerate(steps, start=1):
                state, event, by = step[0], step[1], step[2]
                self.tasks.insert_transition(
                    tx,
                    task_id=doc["task_id"],
                    seq=seq,
                    from_state=previous,
                    to_state=state,
                    event=event,
                    by=by,
                    at=now,
                    applied=1,
                )
                previous = state
            self.ledger.audit(
                tx,
                at=now,
                actor=str(steps[-1][2]),
                action="task.create",
                outcome="ok",
                trace_id=doc.get("trace_id"),
                task_id=doc["task_id"],
                event_id=doc.get("event_id"),
                corpid=envelope.get("corpid"),
                chat_id=envelope.get("chat_id"),
                user_id=envelope.get("initiator_user_id"),
                lane="transaction",
                object_type="invoice_task",
                object_id=doc["task_id"],
                detail={"state": doc["state"], "steps": [step[0] for step in steps]},
            )
        return doc

    # --- 迁移 ---------------------------------------------------------------

    def advance(
        self,
        task_id: str,
        to_state: str,
        *,
        event: str,
        by: str,
        reason: str | None = None,
        evidence_ref: str | None = None,
        patch: Mapping[str, Any] | None = None,
        within: Callable[[sqlite3.Connection], None] | None = None,
    ) -> dict[str, Any]:
        """迁移一次；``within`` 用于在同一事务内追加写入（如加锁），避免"迁移成功但锁没落"。"""
        now = iso(self.clock.now())
        with self.db.transaction() as tx:
            current = self.tasks.load(tx, task_id)
            updated = copy.deepcopy(current)
            if patch:
                for key, value in patch.items():
                    if value is None:
                        updated.pop(key, None)   # None 表示清除该可选字段（如 org_pending）
                    else:
                        updated[key] = value
            updated["state"] = to_state
            updated["updated_at"] = now
            if to_state in TERMINAL_STATES:
                updated["terminal_at"] = now

            entry: dict[str, Any] = {"state": to_state, "at": now, "by": by}
            if reason:
                entry["reason"] = reason
            if evidence_ref:
                entry["evidence_ref"] = evidence_ref
            updated["state_history"] = [*copy.deepcopy(current.get("state_history") or []), entry]

            try:
                validate_task_transition(current["state"], to_state, updated)
                validate(updated, previous=current)
            except ContractValidationError as exc:
                self.ledger.audit(
                    tx,
                    at=now,
                    actor=by,
                    action="task.transition",
                    outcome="denied",
                    task_id=task_id,
                    event_id=current.get("event_id"),
                    corpid=current.get("corpid"),
                    chat_id=current.get("chat_id"),
                    user_id=current.get("initiator_user_id"),
                    lane="transaction",
                    object_type="invoice_task",
                    object_id=task_id,
                    error_code=(exc.error_codes[0] if exc.error_codes else "CONTRACT"),
                    detail={"from": current["state"], "to": to_state},
                )
                raise _as_app_error(exc) from exc

            self._invariants(updated)

            seq = self.tasks.next_seq(tx, task_id)
            self.tasks.insert_transition(
                tx,
                task_id=task_id,
                seq=seq,
                from_state=current["state"],
                to_state=to_state,
                event=event,
                by=by,
                at=now,
                reason=reason,
                evidence_ref=evidence_ref,
                applied=0,
            )
            self.tasks.update(tx, updated)
            if within is not None:
                within(tx)
            self.ledger.audit(
                tx,
                at=now,
                actor=by,
                action="task.transition",
                outcome="ok",
                trace_id=updated.get("trace_id"),
                task_id=task_id,
                event_id=updated.get("event_id"),
                corpid=updated.get("corpid"),
                chat_id=updated.get("chat_id"),
                user_id=updated.get("initiator_user_id"),
                lane="transaction",
                object_type="invoice_task",
                object_id=task_id,
                detail={"from": current["state"], "to": to_state, "event": event},
            )
        return updated

    # --- 非状态写入 ---------------------------------------------------------

    def note(
        self,
        task_id: str,
        *,
        patch: Mapping[str, Any],
        actor: str,
        action: str,
        outcome: str = "ok",
        error_code: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """只写非状态列：``state`` 不变、不产生 ``state_transition``。

        用途是「状态没变但必须留痕」的写入（例如草稿失败：任务仍停在 ``QUOTED`` 等改口径）。
        仍然过契约校验与实现层不变量，不绕过校验直接 UPDATE。
        """
        now = iso(self.clock.now())
        with self.db.transaction() as tx:
            current = self.tasks.load(tx, task_id)
            if current.get("terminal_at"):
                raise AppError(
                    "TASK_TERMINAL",
                    f"任务 {task_id} 已终态，不再接受元数据写入",
                    doc_ref="§2.2 验收 10",
                )
            envelope = self.tasks.envelope_of(tx, task_id)
            updated = copy.deepcopy(current)
            for key, value in patch.items():
                if value is None:
                    updated.pop(key, None)   # None 表示清除该可选字段
                else:
                    updated[key] = value
            updated["updated_at"] = now
            try:
                validate(updated, previous=current)
            except ContractValidationError as exc:
                raise _as_app_error(exc) from exc
            self._invariants(updated)
            self.tasks.update(tx, updated)
            self.ledger.audit(
                tx,
                at=now,
                actor=actor,
                action=action,
                outcome=outcome,
                error_code=error_code,
                trace_id=updated.get("trace_id"),
                task_id=task_id,
                event_id=updated.get("event_id"),
                corpid=envelope.get("corpid"),
                chat_id=envelope.get("chat_id"),
                user_id=envelope.get("initiator_user_id"),
                lane="transaction",
                object_type="invoice_task",
                object_id=task_id,
                detail=dict(detail or {"state": updated["state"]}),
            )
        return updated

    # --- 实现层补充守卫 -----------------------------------------------------

    @staticmethod
    def _invariants(document: Mapping[str, Any]) -> None:
        state = document["state"]
        if state in POST_ORG_STATES:
            if not document.get("seller_name") or not document.get("seller_tax_no"):
                raise AppError(
                    "ORG_SELLER_UNBOUND",
                    f"状态 {state} 必须已绑定主体（seller_name / seller_tax_no 非空）",
                    doc_ref="§3.2.1",
                )
            if not document.get("org_id"):
                raise AppError("ORG_SELLER_UNBOUND", f"状态 {state} 缺少 org_id", doc_ref="§3.2.1")
