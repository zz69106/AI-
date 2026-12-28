"""M1 会话接入层骨架：企微事件帧 → ``SessionEvent`` → 入站守卫 → 业务层。

骨架只实现"能判定"的部分（§2.1 验收 1/2/3/4）：

- 身份五元组缺项 → 拒收；
- ``chat_type != group`` → 拒收（一期只做内部群）；
- ``msg_type != text`` → 拒收，且**不下载 media、不入档**；
- ``event_id`` 重投 → 命中台账唯一键，不再产生第二条回复、第二个任务。

长连接、重连、被动回复窗口属 M1 实现，不在骨架内。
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
from app.gateway.confirm_route import ConfirmRouter
from app.gateway.reply import Reply, ReplySink
from app.orchestrator.pipeline import InvoicePipeline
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
        "chat_name": frame.get("chatname"),
        "user_id": str(frame.get("userid", "")),
        "user_name": frame.get("username"),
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
        "raw_hash": hashlib.sha256(
            json.dumps(frame, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest(),
    }
    return event


def classify_lane(text: str) -> str:
    """车道判定（占位规则，M2 改由模型 tool call 判定，§2.9.1）。

    骨架只用来演示"对话车道不产生事务"（0 个 InvoiceTask、0 次加锁）。
    """
    keywords = ("开票", "开一张", "开张", "开发票", "开 票", "开个票")
    return "transaction" if any(word in text for word in keywords) else "chat"


class SessionGateway:
    def __init__(
        self,
        *,
        db: Database,
        ledger: LedgerRepo,
        pipeline: InvoicePipeline,
        state_machine: StateMachine,
        settings: Any,
        clock: Clock,
        sink: ReplySink,
        confirms: ConfirmRouter | None = None,
    ) -> None:
        self.db = db
        self.ledger = ledger
        self.pipeline = pipeline
        self.state_machine = state_machine
        self.settings = settings
        self.clock = clock
        self.sink = sink
        self.confirms = confirms or ConfirmRouter(
            db=db, tasks=pipeline.tasks, pipeline=pipeline, ledger=ledger, clock=clock
        )

    def ingest(self, frame: Mapping[str, Any]) -> IngestResult:
        now = iso(self.clock.now())
        event = build_event(frame, now=now)

        rejection = self._guard(event)
        if rejection is not None:
            self._record_rejected(event, rejection, now)
            reply = Reply(text=rejection.message)
            self.sink.send(reply)
            return IngestResult(accepted=False, reply=reply, error_code=rejection.code)

        text = event.get("text") or ""
        is_confirm = self.confirms.matches(text)
        # 确认口令本身属于事务车道（会触发不可逆动作），但不是新的开票请求：
        # 必须先于车道关键词判定，否则「确认开票」会被当成缺槽位的开票指令。
        lane = "transaction" if is_confirm else classify_lane(text)
        stored_text = event["text"] if lane == "transaction" else None
        with self.db.transaction() as tx:
            inserted = self.ledger.record(
                tx,
                event,
                lane=lane,
                decision="accepted",
                decision_code=None,
                text=stored_text,
                text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                task_id=None,
                now=now,
            )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane=lane)

        if is_confirm:
            return self._route_confirm(event, lane=lane)

        if lane == "chat":
            reply = Reply(text="（骨架）对话车道：不建任务、不加锁；真实答疑由 M2 接模型后实现。")
            self._mark_replied(event["event_id"], "sent")
            self.sink.send(reply)
            return IngestResult(accepted=True, lane=lane, reply=reply)

        try:
            task = self.pipeline.start(event)
        except AppError as exc:
            reply = Reply(text=f"处理失败：{exc.code}（{exc.message}）")
            self._mark_replied(event["event_id"], "sent")
            self.sink.send(reply)
            return IngestResult(accepted=True, lane=lane, reply=reply, error_code=exc.code)

        with self.db.transaction() as tx:
            self.ledger.attach_task(tx, event["event_id"], task["task_id"], lane=lane)

        reply = Reply(
            text=(
                "已收到开票请求，主体待定。"
                f"任务号末 6 位 {task['task_id'][-6:]}，请在点选入口选择开票主体（凭证 5 分钟内有效）。"
            ),
            task_id=task["task_id"],
        )
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(
            accepted=True,
            lane=lane,
            task_id=task["task_id"],
            reply=reply,
        )

    # --- 内部 ---------------------------------------------------------------

    def _route_confirm(self, event: Mapping[str, Any], *, lane: str) -> IngestResult:
        """群内确认口令 → 确认路由；无论成功失败都必须回一条人话。"""
        routed = self.confirms.route(event)
        if routed.task_id:
            with self.db.transaction() as tx:
                self.ledger.attach_task(tx, event["event_id"], routed.task_id, lane=lane)
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(routed.reply)
        return IngestResult(
            accepted=True,
            lane=lane,
            task_id=routed.task_id,
            reply=routed.reply,
            error_code=routed.error_code,
        )

    def _guard(self, event: Mapping[str, Any]) -> AppError | None:
        try:
            validate(event)
        except ContractValidationError as exc:
            first = exc.issues[0]
            code = exc.error_codes[0] if exc.error_codes else RULE_TO_CODE.get(first.rule, first.rule)
            return AppError(code, first.message, doc_ref=first.doc_ref)
        if event["corpid"] != self.settings.corpid:
            return AppError(
                "SESSION_CORPID_MISMATCH",
                "事件 corpid 与配置不一致，拒收",
                doc_ref="§3.1",
            )
        return None

    def _record_rejected(self, event: Mapping[str, Any], rejection: AppError, now: str) -> None:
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

    def _mark_replied(self, event_id: str, state: str) -> None:
        with self.db.transaction() as tx:
            self.ledger.set_reply_state(tx, event_id, state)
