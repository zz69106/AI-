"""M1 会话接入层：企微事件帧 → ``SessionEvent`` → 入站守卫 → 模型意图 → 业务层。

S2 起车道判定只由模型 tool call 决定（路线图 §2.9）：

- 模型没有发起 tool call → 闲聊车道，**不建任务、不加锁**；
- 模型发起 tool call → 开票车道，槽位齐全建 ``NEED_ORG``，缺槽位建 ``NEED_CLARIFY``；
- 模型编造客户事实 / 模型或工具失败 → 拦下并原样转述，不写任务。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

from contracts.validator import ContractValidationError, validate

from app.clock import Clock, iso, parse_iso, plus
from app.domain.state_machine import StateMachine
from app.errors import AppError
from app.gateway.reply import Reply, ReplySink
from app.orchestrator.intent import IntentResolver
from app.orchestrator.pipeline import InvoicePipeline
from app.orchestrator.slots import IntentOutcome
from app.storage.db import Database
from app.storage.repo_ledger import LedgerRepo


# 契约规则 → §3.5 错误码（契约未给码的保持规则 ID，不虚构 GW-00x）
RULE_TO_CODE = {
    "SESSION_CHAT_TYPE_REJECTED": "GW-001",
}


@dataclass(frozen=True)
class IngestResult:
    accepted: bool
    duplicate: bool = False
    lane: str | None = None
    task_id: str | None = None
    reply: Reply | None = None
    error_code: str | None = None


def build_event(frame: Mapping[str, Any], *, now: str) -> dict[str, Any]:
    """把企微帧（字段名沿用企微）映射成 ``SessionEvent v1``。"""
    received_at = str(frame.get("received_at") or now)
    event = {
        "schema_version": "session_event/1",
        "event_id": str(frame["msgid"]),
        "trace_id": str(frame.get("trace_id") or f"tr-{frame['msgid']}"),
        "source": str(frame.get("source", "ws")),
        "msg_type": str(frame.get("msgtype", "text")),
        "corpid": str(frame.get("corpid", "")),
        "agent_id": str(frame.get("agent_id", "")),
        "chat_id": str(frame.get("chatid", "")),
        "chat_type": str(frame.get("chattype", "group")),
        "user_id": str(frame.get("userid", "")),
        "text": str(frame.get("text", "")).strip(),
        "attachments": [],
        "received_at": received_at,
        "reply": {
            "mode": "passive",
            "token": str(frame.get("reply_token", "demo-token")),
            "expire_at": iso(plus(parse_iso(received_at), seconds=60)),
        },
        "idempotency_key": f"{frame.get('corpid', '')}:{frame.get('chatid', '')}:{frame['msgid']}",
        "degraded": False,
        # 长连接入口传入的是「已映射的扁平帧」，原始 SDK 帧的哈希由适配层算好放进 raw_hash；
        # 没有传入时保持骨架行为，对当前字典求哈希。
        "raw_hash": str(frame.get("raw_hash") or hashlib.sha256(
            json.dumps(frame, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()),
    }
    # 可选字段「缺失」与「显式 null」不同：契约要求出现时必须是字符串。
    if frame.get("chatname") is not None:
        event["chat_name"] = str(frame["chatname"])
    if frame.get("username") is not None:
        event["user_name"] = str(frame["username"])
    return event


class SessionGateway:
    def __init__(
        self,
        *,
        db: Database,
        ledger: LedgerRepo,
        pipeline: InvoicePipeline,
        state_machine: StateMachine,
        intent: IntentResolver,
        settings: Any,
        clock: Clock,
        sink: ReplySink,
    ) -> None:
        self.db = db
        self.ledger = ledger
        self.pipeline = pipeline
        self.state_machine = state_machine
        self.intent = intent
        self.settings = settings
        self.clock = clock
        self.sink = sink

    def ingest(self, frame: Mapping[str, Any]) -> IngestResult:
        now = iso(self.clock.now())
        event = build_event(frame, now=now)

        rejection = self._guard(event)
        if rejection is not None:
            inserted = self._record_rejected(event, rejection, now)
            if not inserted:
                # 同一 msgid 的重复投递：台账唯一键已存在，不再产生第二条回复。
                return IngestResult(accepted=False, duplicate=True, error_code=rejection.code)
            if event.get("msg_type") == "event":
                # enter_chat 等事件走 welcome 通道（aibot_respond_welcome_msg），
                # S1 只做入站落库，不发普通被动回复；台账记 skipped。
                self._mark_replied(event["event_id"], "skipped")
                return IngestResult(accepted=False, error_code=rejection.code)
            reply = Reply(text=rejection.message)
            self._mark_replied(event["event_id"], "sent")
            self.sink.send(reply)
            return IngestResult(accepted=False, reply=reply, error_code=rejection.code)

        # 先看幂等键，避免同一条消息重复调用模型。
        with self.db.transaction() as tx:
            if self.ledger.by_event(tx, event["event_id"]) is not None:
                return IngestResult(accepted=False, duplicate=True)

        outcome = self.intent.resolve(event)
        lane = outcome.lane
        if outcome.has_failure:
            return self._finish_failure(event, outcome, now)
        if outcome.is_blocked:
            return self._finish_blocked(event, outcome, now)
        if outcome.is_chat:
            return self._finish_chat(event, outcome, now)

        return self._finish_transaction(event, outcome, now)

    # --- 车道分流 -----------------------------------------------------------

    def _finish_chat(self, event: Mapping[str, Any], outcome: IntentOutcome, now: str) -> IngestResult:
        inserted = self._record(
            event,
            lane="chat",
            decision="accepted",
            decision_code=None,
            text=None,
            task_id=None,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane="chat")
        reply = Reply(text=outcome.reply_text or "（闲聊）")
        self._audit_intent(event, outcome, outcome_label="ok", now=now)
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(accepted=True, lane="chat", reply=reply)

    def _finish_transaction(
        self, event: Mapping[str, Any], outcome: IntentOutcome, now: str
    ) -> IngestResult:
        extraction = outcome.extraction
        if extraction is None:
            return self._finish_failure(event, outcome, now)

        resolution = None
        if not extraction.missing:
            # 建单前先解析「会话可开 C ∩ 用户可开 U」：0 家直接拒收，不建任务。
            resolution = self.pipeline.resolve_org(event)
            if resolution.is_reject:
                return self._finish_org_rejected(event, resolution, now)

        inserted = self._record(
            event,
            lane="transaction",
            decision="accepted",
            decision_code=None,
            text=event["text"],
            task_id=None,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane="transaction")

        try:
            if extraction.missing:
                task = self.pipeline.create_clarify(
                    event,
                    extraction=extraction,
                    tool_calls=outcome.tool_calls,
                    model_input_hash=outcome.model_input_hash,
                    model_output_hash=outcome.model_output_hash,
                )
                reply_text = extraction.clarify_question
            else:
                task = self.pipeline.begin(
                    event,
                    extraction=extraction,
                    tool_calls=outcome.tool_calls,
                    model_input_hash=outcome.model_input_hash,
                    model_output_hash=outcome.model_output_hash,
                    resolution=resolution,
                )
                if resolution is not None and resolution.is_auto:
                    reply_text = (
                        f"已收到开票请求，{resolution.message}。"
                        f"任务号末 6 位 {task['task_id'][-6:]}，已进入后续处理。"
                    )
                else:
                    reply_text = (
                        "已收到开票请求，主体待定。"
                        f"任务号末 6 位 {task['task_id'][-6:]}，"
                        "该会话可开主体不止一家：选项只发给发起人（1v1），"
                        "请发起人回复序号确认（5 分钟内有效），不在群内展示名单。"
                    )
        except AppError as exc:
            reply = Reply(text=f"处理失败：{exc.code}（{exc.message}）")
            self._audit_intent(event, outcome, outcome_label="error", now=now, error_code=exc.code)
            self._mark_replied(event["event_id"], "sent")
            self.sink.send(reply)
            return IngestResult(
                accepted=True, lane="transaction", reply=reply, error_code=exc.code
            )

        with self.db.transaction() as tx:
            self.ledger.attach_task(tx, event["event_id"], task["task_id"], lane="transaction")
        self._audit_intent(
            event,
            outcome,
            outcome_label="ok",
            now=now,
            extra={"missing": list(extraction.missing), "state": task["state"]},
        )
        reply = Reply(text=reply_text, task_id=task["task_id"])
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(accepted=True, lane="transaction", task_id=task["task_id"], reply=reply)

    def _finish_org_rejected(
        self, event: Mapping[str, Any], resolution: Any, now: str
    ) -> IngestResult:
        code = resolution.code or "CHAT_BIND_REJECTED"
        inserted = self._record(
            event,
            lane="transaction",
            decision="rejected",
            decision_code=code,
            text=None,
            task_id=None,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane="transaction")
        with self.db.transaction() as tx:
            self.ledger.audit(
                tx,
                at=now,
                actor=event.get("user_id") or "system",
                action="org.resolve",
                outcome="denied",
                trace_id=event.get("trace_id"),
                event_id=event["event_id"],
                corpid=event.get("corpid"),
                chat_id=event.get("chat_id"),
                user_id=event.get("user_id"),
                lane="transaction",
                object_type="session_event",
                object_id=event["event_id"],
                error_code=code,
                detail={
                    "scope": resolution.scope,
                    "binding_count": resolution.binding_count,
                },
            )
        reply = Reply(text=resolution.message)
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(accepted=False, lane="transaction", reply=reply, error_code=code)

    def _finish_blocked(self, event: Mapping[str, Any], outcome: IntentOutcome, now: str) -> IngestResult:
        code = outcome.blocked_code or "MODEL_FACT_UNVERIFIED"
        inserted = self._record(
            event,
            lane="transaction",
            decision="rejected",
            decision_code=code,
            text=None,
            task_id=None,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane="transaction")
        reply = Reply(text=outcome.blocked_text or "模型输出未通过核验，已拦下。")
        self._audit_intent(event, outcome, outcome_label="denied", now=now, error_code=code)
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(accepted=False, lane="transaction", reply=reply, error_code=code)

    def _finish_failure(self, event: Mapping[str, Any], outcome: IntentOutcome, now: str) -> IngestResult:
        code = outcome.failure_code or "MODEL_CALL_FAILED"
        inserted = self._record(
            event,
            lane=outcome.lane,
            decision="rejected",
            decision_code=code,
            text=None,
            task_id=None,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane=outcome.lane)
        reply = Reply(text=outcome.failure_text or "模型调用失败")
        self._audit_intent(event, outcome, outcome_label="error", now=now, error_code=code)
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(
            accepted=False, lane=outcome.lane, reply=reply, error_code=code
        )

    # --- 内部 ---------------------------------------------------------------

    def _guard(self, event: Mapping[str, Any]) -> AppError | None:
        try:
            validate(event)
        except ContractValidationError as exc:
            first = exc.issues[0]
            code = exc.error_codes[0] if exc.error_codes else RULE_TO_CODE.get(first.rule, first.rule)
            return AppError(code, first.message, doc_ref=first.doc_ref)
        missing = [
            name
            for name in ("event_id", "corpid", "agent_id", "user_id")
            if not str(event.get(name) or "").strip()
        ]
        if missing:
            return AppError(
                "SESSION_IDENTITY_MISSING",
                f"身份五元组缺项：{'、'.join(missing)}",
                doc_ref="§3.1",
            )
        # 单聊 chatid 为空是企微协议的正常情况（官方：chatid 仅群聊返回）；
        # 群聊缺 chatid 才是身份不完整，必须拒收并留台账。
        if event["chat_type"] == "group" and not str(event.get("chat_id") or "").strip():
            return AppError(
                "SESSION_GROUP_CHAT_ID_MISSING",
                "群聊事件缺少 chatid（单聊 chatid 为空是正常情况）",
                doc_ref="§3.1",
            )
        if event["corpid"] != self.settings.corpid:
            return AppError(
                "SESSION_CORPID_MISMATCH",
                "事件 corpid 与配置不一致，拒收",
                doc_ref="§3.1",
            )
        return None

    def _record(
        self,
        event: Mapping[str, Any],
        *,
        lane: str | None,
        decision: str,
        decision_code: str | None,
        text: str | None,
        task_id: str | None,
        now: str,
    ) -> bool:
        with self.db.transaction() as tx:
            return self.ledger.record(
                tx,
                event,
                lane=lane,
                decision=decision,
                decision_code=decision_code,
                text=text,
                text_sha256=hashlib.sha256((event.get("text") or "").encode("utf-8")).hexdigest(),
                task_id=task_id,
                now=now,
            )

    def _record_rejected(self, event: Mapping[str, Any], rejection: AppError, now: str) -> bool:
        with self.db.transaction() as tx:
            inserted = self.ledger.record(
                tx,
                event,
                lane=None,
                decision="rejected",
                decision_code=rejection.code,
                text=None,
                text_sha256=hashlib.sha256((event.get("text") or "").encode("utf-8")).hexdigest(),
                task_id=None,
                now=now,
            )
            if inserted:
                self.ledger.audit(
                    tx,
                    at=now,
                    actor="system",
                    action="ingress.reject",
                    outcome="denied",
                    trace_id=event.get("trace_id"),
                    event_id=event["event_id"],
                    corpid=event.get("corpid"),
                    chat_id=event.get("chat_id"),
                    user_id=event.get("user_id"),
                    lane="system",
                    object_type="session_event",
                    object_id=event["event_id"],
                    error_code=rejection.code,
                    detail={"msg_type": event.get("msg_type"), "chat_type": event.get("chat_type")},
                )
        return inserted

    def _audit_intent(
        self,
        event: Mapping[str, Any],
        outcome: IntentOutcome,
        *,
        outcome_label: str,
        now: str,
        error_code: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        detail: dict[str, Any] = {
            "tool_calls": [str(item.get("tool")) for item in outcome.tool_calls],
            "tool_count": len(outcome.tool_calls),
        }
        if extra:
            detail.update(extra)
        with self.db.transaction() as tx:
            self.ledger.audit(
                tx,
                at=now,
                actor=event.get("user_id") or "system",
                action="intent.resolve",
                outcome=outcome_label,
                trace_id=event.get("trace_id"),
                event_id=event["event_id"],
                corpid=event.get("corpid"),
                chat_id=event.get("chat_id"),
                user_id=event.get("user_id"),
                lane=outcome.lane or "system",
                object_type="session_event",
                object_id=event["event_id"],
                error_code=error_code,
                detail=detail,
            )

    def _mark_replied(self, event_id: str, state: str) -> None:
        with self.db.transaction() as tx:
            self.ledger.set_reply_state(tx, event_id, state)
