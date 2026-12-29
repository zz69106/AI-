"""群内确认路由：把群里那句「确认开票」接到 ``pipeline.confirm_invoice``。

在此之前确认只能敲命令行，群里说「确认开票」会被当成新的开票请求（槽位缺失）而失败。
这里补上路由，并且刻意加了三道自我保护：

1. **只认发起人**：候选任务查询条件里直接带 ``initiator_user_id``，
   别人在同一个群说同样的话根本查不到任务，回复与「没有待确认任务」完全一致（不泄露有无）；
2. **二次确认**：第一句只「上膛」（窗口默认 5 分钟），窗口内第二句才真正提交；
   窗口过期或被清理都要人来重新发起，绝不因为"上次那句"而直接开票；
3. **状态闸门**：只有 ``AWAIT_CONFIRM`` 的任务可被路由，其余状态给人话说明，不静默。

回复只出现「掩码购方名 + 金额 + 单号尾号」；税号、发票号以外的敏感信息一律不回显。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from app.clock import Clock, iso, parse_iso, plus
from app.errors import AppError
from app.gateway.reply import Reply
from app.orchestrator.pipeline import CONFIRM_TOKEN, InvoicePipeline, mask_name, yuan
from app.storage.db import Database
from app.storage.repo_confirm import ConfirmIntentRepo
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_task import TaskRepo

# 二次确认窗口：从第一句「确认开票」算起
CONFIRM_WINDOW_MINUTES = 5

# 口令必须自成一句：允许「确认开票」「确认开票 123456」「确认开票：123456」
_CONFIRM_RE = re.compile(r"^确认开票[:：#]?([0-9A-Za-z]{4,8})?$")

# 已知错误码 → 群里的人话（不暴露内部路径与税号）
_CONFIRM_ERROR_TEXT = {
    "CONFIRM_DISABLED": "真开票开关未开启（lemon.allow_confirm=false），本次未提交。",
    "CONFIRM_NOT_AUTHORIZED": "你不在授权确认人名单里，无法确认开票，本次未提交。",
    "CONFIRM_STATE_INVALID": "该任务当前状态不能确认（可能已提交、已过期待确认或已作废），本次未提交。",
    "CONFIRM_NO_TASK_FILE": "任务文件缺失（草稿没有真实生成），本次未提交；请先重新生成草稿。",
    "CONFIRM_LOCK_HELD": "同主体同额的另一笔任务正在处理，防重复锁未释放，本次未提交。",
    "CONFIRM_DUPLICATE_SUCCEEDED": "同一张票已经开成功过，禁止重复提交，本次未提交。",
    "CONFIRM_UNKNOWN_NO_RETRY": "上一次提交结果未确定（UNKNOWN），禁止重试，请先人工对账。",
    "CONFIRM_ATTEMPT_EXHAUSTED": "提交次数已达上限，只能人工对账。",
    "CONFIRM_LOCK_MISSING": "任务缺少防重复锁键（主体未绑定），本次未提交。",
    "CONFIRM_NO_PORT": "真提交适配器未装配，本次未提交。",
    "CONFIRM_TOKEN_MISMATCH": "确认口令不完整，本次未提交。",
}


@dataclass(frozen=True)
class ConfirmIntent:
    tail: str | None = None


@dataclass(frozen=True)
class RouteResult:
    reply: Reply
    task_id: str | None = None
    error_code: str | None = None


def parse_confirm_intent(text: str) -> ConfirmIntent | None:
    """整句匹配确认口令（可带单号尾号）；模糊句、带别的话都不算。"""
    normalized = re.sub(r"[\s\u3000]+", "", text or "")
    match = _CONFIRM_RE.match(normalized)
    if not match:
        return None
    return ConfirmIntent(tail=(match.group(1) or None))


class ConfirmRouter:
    def __init__(
        self,
        *,
        db: Database,
        tasks: TaskRepo,
        pipeline: InvoicePipeline,
        ledger: LedgerRepo,
        clock: Clock,
        intents: ConfirmIntentRepo | None = None,
    ) -> None:
        self.db = db
        self.tasks = tasks
        self.pipeline = pipeline
        self.ledger = ledger
        self.clock = clock
        self.intents = intents or ConfirmIntentRepo()

    def matches(self, text: str) -> bool:
        return parse_confirm_intent(text) is not None

    # --- 主入口 -------------------------------------------------------------

    def route(self, event: Mapping[str, Any]) -> RouteResult:
        intent = parse_confirm_intent(event.get("text") or "")
        if intent is None:
            raise ValueError("不是确认口令，不应进入确认路由")

        chat_id = str(event.get("chat_id") or "")
        user_id = str(event.get("user_id") or "")
        now = iso(self.clock.now())

        with self.db.transaction() as tx:
            candidates = self.tasks.awaiting_confirm(
                tx, chat_id=chat_id, initiator_user_id=user_id
            )
        if intent.tail:
            tail = intent.tail.lower()
            candidates = [task for task in candidates if str(task["task_id"]).lower().endswith(tail)]

        if not candidates:
            # 草稿阶段「参数不全 / 客户不存在」已把任务退回 NEED_CLARIFY：
            # 这时用户再来确认，必须给一句能照做的人话，而不是干巴巴的「没有待确认任务」。
            clarify = self._clarify_task(user_id)
            if clarify is not None:
                task_id = str(clarify["task_id"])
                self._audit(
                    event,
                    action="confirm.route",
                    outcome="denied",
                    error_code="CONFIRM_NEED_CLARIFY",
                    task_id=task_id,
                )
                return RouteResult(
                    reply=Reply(text=self.pipeline.clarify_hint(clarify), task_id=task_id),
                    task_id=task_id,
                    error_code="CONFIRM_NEED_CLARIFY",
                )
            self._audit(event, action="confirm.route", outcome="denied", error_code="CONFIRM_NO_TASK")
            return RouteResult(
                reply=Reply(
                    text=(
                        "没有找到你（发起人）待确认的开票任务。"
                        "确认只认任务发起人，本次未做任何提交。"
                    )
                ),
                error_code="CONFIRM_NO_TASK",
            )

        if len(candidates) > 1:
            tails = "、".join(str(task["task_id"])[-6:] for task in candidates[:5])
            self._audit(
                event,
                action="confirm.route",
                outcome="denied",
                error_code="CONFIRM_AMBIGUOUS",
                task_id=str(candidates[0]["task_id"]),
            )
            return RouteResult(
                reply=Reply(
                    text=(
                        f"你有 {len(candidates)} 笔待确认任务，请回复「{CONFIRM_TOKEN} + 单号尾号」"
                        f"指定其中一笔（尾号：{tails}）。本次未提交。"
                    ),
                    task_id=str(candidates[0]["task_id"]),
                ),
                task_id=str(candidates[0]["task_id"]),
                error_code="CONFIRM_AMBIGUOUS",
            )

        return self._route_single(candidates[0], event, now)

    # --- 内部 ---------------------------------------------------------------

    def _clarify_task(self, user_id: str) -> Mapping[str, Any] | None:
        """发起人名下最近一笔「已退回澄清」的任务（草稿确定失败的那种）。"""
        if not user_id:
            return None
        with self.db.transaction() as tx:
            row = tx.execute(
                """
                SELECT * FROM invoice_task
                 WHERE initiator_user_id = ?
                   AND state = 'NEED_CLARIFY'
                   AND draft_result_json IS NOT NULL
                 ORDER BY updated_at DESC
                 LIMIT 1
                """,
                (user_id,),
            ).fetchone()
        return None if row is None else self.tasks.from_row(row)

    def _route_single(
        self, task: Mapping[str, Any], event: Mapping[str, Any], now: str
    ) -> RouteResult:
        task_id = str(task["task_id"])
        chat_id = str(event.get("chat_id") or "")
        user_id = str(event.get("user_id") or "")

        with self.db.transaction() as tx:
            armed = self.intents.get(tx, task_id)

        if armed is None:
            self._arm(task, event, now)
            return RouteResult(reply=Reply(text=self._arm_text(task), task_id=task_id), task_id=task_id)

        # 上膛记录只对人、对群生效；查询已经过滤过，这里再兜一层
        if armed["user_id"] != user_id or armed["chat_id"] != chat_id:
            self._audit(event, action="confirm.route", outcome="denied", error_code="CONFIRM_NOT_INITIATOR", task_id=task_id)
            return RouteResult(
                reply=Reply(text="确认只认任务发起人，本次未提交。", task_id=task_id),
                task_id=task_id,
                error_code="CONFIRM_NOT_INITIATOR",
            )

        if parse_iso(str(armed["expire_at"])) <= self.clock.now():
            self._clear(task_id)
            self._audit(event, action="confirm.route", outcome="denied", error_code="CONFIRM_WINDOW_EXPIRED", task_id=task_id)
            return RouteResult(
                reply=Reply(
                    text=(
                        f"确认已过期（窗口 {CONFIRM_WINDOW_MINUTES} 分钟），本次未提交。"
                        f"如仍需开票，请重新发送「{CONFIRM_TOKEN}」开始新的确认。"
                    ),
                    task_id=task_id,
                ),
                task_id=task_id,
                error_code="CONFIRM_WINDOW_EXPIRED",
            )

        # 第二句：消费窗口后提交；失败也要给人话
        self._clear(task_id)
        try:
            updated, reply = self.pipeline.confirm_invoice(
                task_id, confirmer=user_id, confirmation=CONFIRM_TOKEN
            )
        except AppError as exc:
            self._audit(
                event,
                action="confirm.route",
                outcome="denied" if exc.code.startswith("CONFIRM") else "error",
                error_code=exc.code,
                task_id=task_id,
            )
            return RouteResult(
                reply=Reply(text=self._error_text(exc), task_id=task_id),
                task_id=task_id,
                error_code=exc.code,
            )
        except Exception as exc:                       # noqa: BLE001 - 群里必须有回复，不能沉默
            self._audit(event, action="confirm.route", outcome="error", error_code="CONFIRM_ROUTE_ERROR", task_id=task_id)
            return RouteResult(
                reply=Reply(
                    text=f"确认过程中出现异常（{type(exc).__name__}），是否已开票未知，请人工核对后再操作。",
                    task_id=task_id,
                ),
                task_id=task_id,
                error_code="CONFIRM_ROUTE_ERROR",
            )

        self._audit(event, action="confirm.route", outcome="ok", error_code=None, task_id=task_id)
        return RouteResult(reply=reply, task_id=str(updated["task_id"]))

    def _arm(self, task: Mapping[str, Any], event: Mapping[str, Any], now: str) -> None:
        task_id = str(task["task_id"])
        with self.db.transaction() as tx:
            # 重新上膛时顺手清掉别的任务的过期记录（本任务马上会被 upsert 覆盖）
            self.intents.purge_expired(tx, now)
            self.intents.arm(
                tx,
                task_id=task_id,
                chat_id=str(event.get("chat_id") or ""),
                user_id=str(event.get("user_id") or ""),
                armed_at=now,
                expire_at=iso(plus(self.clock.now(), minutes=CONFIRM_WINDOW_MINUTES)),
                now=now,
            )
        self._audit(event, action="confirm.arm", outcome="ok", error_code=None, task_id=task_id)

    def _clear(self, task_id: str) -> None:
        with self.db.transaction() as tx:
            self.intents.clear(tx, task_id)

    def _arm_text(self, task: Mapping[str, Any]) -> str:
        return (
            f"收到确认请求：{mask_name(str(task['buyer_name']))}｜{yuan(int(task['amount_with_tax']))}"
            f"｜单号尾号 {str(task['task_id'])[-6:]}。"
            f"为防止误触，请在 {CONFIRM_WINDOW_MINUTES} 分钟内再回复一次「{CONFIRM_TOKEN}」才会真正提交；"
            "只发这一句不会开票。"
        )

    @staticmethod
    def _error_text(exc: AppError) -> str:
        known = _CONFIRM_ERROR_TEXT.get(exc.code)
        if known:
            return known
        return f"确认失败（{exc.code}）：{exc.message}。本次未提交。"

    def _audit(
        self,
        event: Mapping[str, Any],
        *,
        action: str,
        outcome: str,
        error_code: str | None,
        task_id: str | None = None,
    ) -> None:
        now = iso(self.clock.now())
        with self.db.transaction() as tx:
            self.ledger.audit(
                tx,
                at=now,
                actor=str(event.get("user_id") or "unknown"),
                action=action,
                outcome=outcome,
                error_code=error_code,
                trace_id=event.get("trace_id"),
                task_id=task_id,
                event_id=event.get("event_id"),
                corpid=event.get("corpid"),
                chat_id=event.get("chat_id"),
                user_id=event.get("user_id"),
                lane="transaction",
                object_type="invoice_task" if task_id else "session_event",
                object_id=task_id or event.get("event_id"),
                detail={"chat_type": event.get("chat_type")},
            )
