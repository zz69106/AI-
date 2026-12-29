"""M1 会话接入层：企微事件帧 → ``SessionEvent`` → 入站守卫 → 模型意图 → 业务层。

S2 起车道判定只由模型 tool call 决定（路线图 §2.9）：

- 模型没有发起 tool call → 闲聊车道，**不建任务、不加锁**；
- 模型发起 tool call → 开票车道，槽位齐全建 ``NEED_ORG``，缺槽位建 ``NEED_CLARIFY``；
- 模型编造客户事实 / 模型或工具失败 → 拦下并原样转述，不写任务。

S8 起单聊不再一律拒收（T-6 真机已确认单聊能收能回）。单聊与群聊的差别只有三点：

- 单聊没有 ``chatid``（企微协议正常形态），会话键取 ``user_id``；
- 单聊里存在本人 pending 主体候选时，任意内容先列候选、回序号即出票兑换；
- 单聊里没有 pending 时，与群聊一样走模型正常解析（闲聊 / 开票指令）。

群里永远不列候选名单这条硬规则不变。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from contracts.validator import ContractValidationError, validate

from app.clock import Clock, iso, parse_iso, plus
from app.domain.state_machine import StateMachine
from app.errors import AppError
from app.gateway.confirm_route import ConfirmRouter
from app.gateway.reply import Reply, ReplySink
from app.orchestrator.intent import IntentResolver
from app.orchestrator.pipeline import ORG_PENDING_MINUTES, InvoicePipeline
from app.orchestrator.slots import IntentOutcome
from app.storage.db import Database
from app.storage.repo_last_message import ChatLastMessageRepo
from app.storage.repo_ledger import LedgerRepo

_INDEX_RE = re.compile(r"^[0-9]{1,3}$")


def session_key(chat_type: str, chat_id: str, user_id: str) -> str:
    """会话键：群聊用 ``chat_id``，单聊用 ``user_id``（企微单聊没有 chatid）。"""
    return user_id if chat_type == "single" else chat_id


def event_session_key(event: Mapping[str, Any]) -> str:
    return session_key(
        str(event.get("chat_type") or "group"),
        str(event.get("chat_id") or ""),
        str(event.get("user_id") or ""),
    )


def parse_index(text: str) -> int | None:
    """把「1」「2」「03」识别为序号；其它内容返回 ``None``（当作"要看候选"）。"""
    value = str(text or "").strip()
    if not _INDEX_RE.match(value):
        return None
    return int(value)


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
    chat_type = str(frame.get("chattype", "group"))
    chat_id = str(frame.get("chatid", ""))
    user_id = str(frame.get("userid", ""))
    event = {
        "schema_version": "session_event/1",
        "event_id": str(frame["msgid"]),
        "trace_id": str(frame.get("trace_id") or f"tr-{frame['msgid']}"),
        "source": str(frame.get("source", "ws")),
        "msg_type": str(frame.get("msgtype", "text")),
        "corpid": str(frame.get("corpid", "")),
        "agent_id": str(frame.get("agent_id", "")),
        "chat_id": chat_id,
        "chat_type": chat_type,
        "user_id": user_id,
        "text": str(frame.get("text", "")).strip(),
        "attachments": [],
        "received_at": received_at,
        "reply": {
            "mode": "passive",
            "token": str(frame.get("reply_token", "demo-token")),
            "expire_at": iso(plus(parse_iso(received_at), seconds=60)),
        },
        # 单聊没有 chatid：会话键取 user_id，否则所有人的单聊会撞到同一个空键。
        "idempotency_key": ":".join(
            (str(frame.get("corpid", "")), session_key(chat_type, chat_id, user_id), str(frame["msgid"]))
        ),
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
        last_messages: ChatLastMessageRepo | None = None,
        confirms: ConfirmRouter | None = None,
    ) -> None:
        self.db = db
        self.ledger = ledger
        self.pipeline = pipeline
        self.state_machine = state_machine
        self.intent = intent
        self.settings = settings
        self.clock = clock
        self.sink = sink
        self.last_messages = last_messages or ChatLastMessageRepo()
        self.confirms = confirms or ConfirmRouter(
            db=db, tasks=pipeline.tasks, pipeline=pipeline, ledger=ledger, clock=clock
        )

    def ingest(self, frame: Mapping[str, Any]) -> IngestResult:
        now = iso(self.clock.now())
        event = build_event(frame, now=now)
        # 所有入站消息都更新「最近消息」缓存（含闲聊 / 被拒 / 事件）；
        # 它不是审计、不进模型上下文，每会话只留最新一条。
        self._remember_last_message(event, now)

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

        # 单聊：本人名下还有「主体待定」任务时，先处理序号选择，不再走模型。
        if event["chat_type"] == "single":
            handled = self._handle_single_pending(event, now)
            if handled is not None:
                return handled

        # 两段式确认的第二句（「确认开票」/「确认开票 3f2a1b」）必须先于意图解析拦截：
        # 它是事务车道里的不可逆动作，但不是新的开票请求；交给模型会被判成缺槽位指令。
        if self.confirms.matches(event.get("text") or ""):
            return self._route_confirm(event, lane="transaction", now=now)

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
                elif event["chat_type"] == "single":
                    # 单聊本身就是 1v1：直接列候选，不让用户再发一条消息来取名单。
                    choices = self.pipeline.private_choices(
                        task["task_id"], user_id=str(event["user_id"])
                    )
                    reply_text = (
                        f"已收到开票请求，主体待定。任务号末 6 位 {task['task_id'][-6:]}。\n"
                        f"{choices['prompt']}"
                    )
                else:
                    reply_text = (
                        "已收到开票请求，主体待定。"
                        f"任务号末 6 位 {task['task_id'][-6:]}，"
                        "该会话可开主体不止一家：选项只发给发起人（1v1），"
                        f"请发起人私聊机器人回复序号确认（{ORG_PENDING_MINUTES} 分钟内有效），"
                        "不在群内展示名单。"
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

    # --- 单聊：主体待定任务的序号选择 ---------------------------------------

    def _handle_single_pending(
        self, event: Mapping[str, Any], now: str
    ) -> IngestResult | None:
        """单聊里发起人本人还有 pending 候选时的两条分支。

        - 内容是纯数字 → 按序号出票并兑换；
        - 其它任意内容（哪怕只是「选主体」）→ 列候选名单。

        没有 pending 返回 ``None``，调用方继续走普通解析（闲聊 / 开票指令）。
        """
        pending = self.pipeline.pending_selection(user_id=str(event["user_id"]))
        if pending is None:
            return None
        index = parse_index(str(event.get("text") or ""))
        if index is None:
            return self._finish_single_choices(event, pending, now)
        return self._finish_single_choose(event, pending, index, now)

    def _finish_single_choices(
        self, event: Mapping[str, Any], pending: Mapping[str, Any], now: str
    ) -> IngestResult:
        task_id = str(pending["task_id"])
        inserted = self._record(
            event,
            lane="transaction",
            decision="accepted",
            decision_code=None,
            text=event["text"],
            task_id=task_id,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane="transaction")

        text = (
            f"你有一笔待选主体的开票任务（任务号末 6 位 {task_id[-6:]}）。\n"
            f"{pending['prompt']}"
        )
        extra = int(pending.get("pending_count") or 1) - 1
        if extra > 0:
            text += f"\n（你还有 {extra} 个待选任务，本次只列最近一条。）"
        reply = Reply(text=text, task_id=task_id)
        self._audit_selection(
            event,
            task_id=task_id,
            action="org.choices",
            now=now,
            detail={"count": len(pending.get("candidates") or [])},
        )
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(accepted=True, lane="transaction", task_id=task_id, reply=reply)

    def _finish_single_choose(
        self,
        event: Mapping[str, Any],
        pending: Mapping[str, Any],
        index: int,
        now: str,
    ) -> IngestResult:
        task_id = str(pending["task_id"])
        user_id = str(event["user_id"])
        try:
            task = self.pipeline.choose_org(task_id, index=index, user_id=user_id)
        except AppError as exc:
            inserted = self._record(
                event,
                lane="transaction",
                decision="rejected",
                decision_code=exc.code,
                text=None,
                task_id=None,
                now=now,
            )
            if not inserted:
                return IngestResult(accepted=False, duplicate=True, lane="transaction")
            reply = Reply(text=f"选择失败：{exc.message}", task_id=task_id)
            self._audit_selection(
                event,
                task_id=task_id,
                action="org.choose",
                outcome="denied",
                error_code=exc.code,
                now=now,
                detail={"index": index},
            )
            self._mark_replied(event["event_id"], "sent")
            self.sink.send(reply)
            return IngestResult(
                accepted=False, lane="transaction", reply=reply, error_code=exc.code
            )

        inserted = self._record(
            event,
            lane="transaction",
            decision="accepted",
            decision_code=None,
            text=event["text"],
            task_id=task_id,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane="transaction")
        lines = [
            f"已按序号 {index} 选择开票主体：{task['seller_name']}。",
            f"任务号末 6 位 {task_id[-6:]}，已出票并兑换。",
        ]
        # 群里发起、单聊选主体：后续流程回群里继续，单聊不再重复推进。
        if str(pending.get("origin_chat_type") or "") == "group":
            lines.append("请回群里继续后续流程。")
        else:
            lines.append("请继续后续流程。")
        reply = Reply(text="\n".join(lines), task_id=task_id)
        self._audit_selection(
            event,
            task_id=task_id,
            action="org.choose",
            now=now,
            detail={"index": index, "org_id": task["org_id"]},
        )
        self._mark_replied(event["event_id"], "sent")
        self.sink.send(reply)
        return IngestResult(accepted=True, lane="transaction", task_id=task_id, reply=reply)

    def _audit_selection(
        self,
        event: Mapping[str, Any],
        *,
        task_id: str,
        action: str,
        now: str,
        outcome: str = "ok",
        error_code: str | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"session_key": event_session_key(event)}
        if detail:
            payload.update(detail)
        with self.db.transaction() as tx:
            self.ledger.audit(
                tx,
                at=now,
                actor=event.get("user_id") or "system",
                action=action,
                outcome=outcome,
                trace_id=event.get("trace_id"),
                task_id=task_id,
                event_id=event["event_id"],
                corpid=event.get("corpid"),
                chat_id=event.get("chat_id"),
                user_id=event.get("user_id"),
                lane="transaction",
                object_type="invoice_task",
                object_id=task_id,
                error_code=error_code,
                detail=payload,
            )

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

    def _remember_last_message(self, event: Mapping[str, Any], now: str) -> None:
        """更新「最近消息」缓存；没有会话键的消息无法归属，直接跳过。

        注意：这里**不写审计、不做业务判断**。正文由仓储层先打码再截断，
        每会话只保留最新一条；事件（enter_chat 等）同样适用。
        写失败不静默吞掉：缓存与主链路共用同一个运行库，掩盖库故障更危险。
        """
        chat_type = str(event.get("chat_type") or "")
        if chat_type not in ("group", "single") or not event_session_key(event):
            return
        with self.db.transaction() as tx:
            self.last_messages.upsert(
                tx,
                tenant_id=self.settings.tenant_id,
                chat_type=chat_type,
                # 会话口径与 chat_org_binding 一致：群只给 chat_id、单聊只给 user_id。
                chat_id=str(event.get("chat_id") or "") if chat_type == "group" else "",
                user_id=str(event.get("user_id") or "") if chat_type == "single" else "",
                msg_type=str(event.get("msg_type") or ""),
                text=str(event.get("text") or ""),
                received_at=str(event.get("received_at") or now),
                now=now,
            )

    def _route_confirm(self, event: Mapping[str, Any], *, lane: str, now: str) -> IngestResult:
        """确认口令 → 确认路由；无论成功失败都必须回一条人话。

        台账行在这里落（``_record``），路由结果再回填 task_id：确认消息同样是
        「一条消息一条台账」，与开票指令口径一致。
        """
        inserted = self._record(
            event,
            lane=lane,
            decision="accepted",
            decision_code=None,
            text=str(event.get("text") or ""),
            task_id=None,
            now=now,
        )
        if not inserted:
            return IngestResult(accepted=False, duplicate=True, lane=lane)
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
            code = exc.error_codes[0] if exc.error_codes else first.rule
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
