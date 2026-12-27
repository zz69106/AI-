"""看板动作白名单（四个任务动作 + 会话绑定写操作）。

| 动作 | 做什么 | 边界 |
|---|---|---|
| ``resend_pdf`` | 往 ``pending_notify`` 排一条"重发 PDF" | 不直接调企微；投递仍由业务进程做 |
| ``regenerate_short_link`` | 生成/替换 ``console_short_link`` 短链 | 只指向本机存档产物，旧链立即作废 |
| ``reconcile_unknown`` | UNKNOWN → SUCCEEDED / FAILED_FINAL | 复用 ``InvoicePipeline.resolve_unknown``，必须写对账依据 |
| ``backfill`` | 给 SUCCEEDED 且缺产物的任务补录 PDF/OFD/XML | 复用 ``ArchiveService``，单向状态，不覆盖已有产物 |
| ``chat_binding_*`` | 维护群/单聊的可用主体范围 | 只写 ``chat_org_binding`` + 审计；不是人员授权 |

刻意没有的能力：**任何直接改任务状态的入口**。除上面四类任务动作，
看板的写操作只有会话绑定；写入一律经过既有状态机 / 存档服务 / 绑定仓储 / 审计，
不绕过触发器与契约校验。

写连接按动作临时打开（``Database``），动作间用一把锁串行，
看板写入因此不会和主业务进程抢同一个 sqlite 连接。
"""

from __future__ import annotations

import base64
import binascii
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Mapping

from app.adapters.lemon_stub import LemonStub
from app.archive.service import ArchiveService
from app.clock import Clock, iso, plus
from app.domain.state_machine import StateMachine
from app.domain.tax_no import normalize_tax_no
from app.errors import AppError
from app.orchestrator.pipeline import InvoicePipeline
from app.security.local_secret import SecretCipher
from app.storage.db import Database
from app.storage.repo_alias import ChatAliasRepo, normalize_alias
from app.storage.repo_archive import ArchiveRepo
from app.storage.repo_binding import ChatBindingRepo, normalize_target
from app.storage.repo_health import HealthRepo
from app.storage.repo_ledger import LedgerRepo
from app.storage.repo_org import OrgRepo
from app.storage.repo_task import TaskRepo
from app.storage.repo_ticket import TicketRepo

ARCHIVE_ACTOR = "console"
SHORT_LINK_TTL_DAYS = 7
BACKFILL_MAX_BYTES = 10 * 1024 * 1024
BACKFILL_KINDS = ("pdf", "ofd", "xml")
RESEND_QUEUE_TTL_HOURS = 24


class ConsoleActions:
    def __init__(
        self,
        *,
        db_path: Path,
        settings: Any,
        clock: Clock,
        cipher: SecretCipher | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.settings = settings
        self.clock = clock
        self.cipher = cipher or SecretCipher(
            key_path=self.db_path.parent / "console-secret.key"
        )
        self._lock = threading.Lock()

    # --- 装配 ---------------------------------------------------------------

    @contextmanager
    def _stack(self) -> Iterator[SimpleNamespace]:
        db = Database(self.db_path)
        try:
            tasks = TaskRepo()
            tickets = TicketRepo()
            orgs = OrgRepo()
            ledger = LedgerRepo()
            health = HealthRepo()
            bindings = ChatBindingRepo()
            aliases = ChatAliasRepo()
            sm = StateMachine(db, tasks, ledger, self.clock)
            archive = ArchiveService(
                db=db,
                tasks=tasks,
                archive_repo=ArchiveRepo(),
                ledger=ledger,
                clock=self.clock,
                settings=self.settings,
            )
            pipeline = InvoicePipeline(
                db=db,
                state_machine=sm,
                tasks=tasks,
                tickets=tickets,
                orgs=orgs,
                ledger=ledger,
                health=health,
                lemon=LemonStub(),
                settings=self.settings,
                clock=self.clock,
                archive=archive,
            )
            yield SimpleNamespace(
                db=db,
                tasks=tasks,
                ledger=ledger,
                sm=sm,
                pipeline=pipeline,
                archive=archive,
                orgs=orgs,
                bindings=bindings,
                aliases=aliases,
            )
        finally:
            db.close()

    def _now(self) -> str:
        return iso(self.clock.now())

    # --- 1. 重发 PDF --------------------------------------------------------

    def resend_pdf(self, task_id: str, *, actor: str = ARCHIVE_ACTOR, ip: str = "") -> dict[str, Any]:
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                task = stack.tasks.load(tx, task_id)
                envelope = stack.tasks.envelope_of(tx, task_id)
            if task["state"] != "SUCCEEDED":
                raise AppError(
                    "CONSOLE_RESEND_NOT_ALLOWED",
                    f"任务当前状态 {task['state']}，只有 SUCCEEDED 才能重发 PDF",
                    doc_ref="§2.10",
                )
            if task.get("archive_state") != "ARCHIVED" or not task.get("pdf_path"):
                raise AppError(
                    "CONSOLE_RESEND_NO_PDF",
                    "任务还没有已归档的 PDF（archive_state 不是 ARCHIVED）：先补录产物再重发",
                    doc_ref="§2.10",
                )
            payload_ref = str(task["pdf_path"])
            expires_at = iso(plus(self.clock.now(), hours=RESEND_QUEUE_TTL_HOURS))
            with stack.db.transaction() as tx:
                tx.execute(
                    """
                    INSERT INTO pending_notify
                        (task_id, chat_id, user_id, payload_ref, created_at, expire_at,
                         attempts, last_error, delivered_at, state)
                    VALUES (?, ?, ?, ?, ?, ?, 0, NULL, NULL, 'pending')
                    ON CONFLICT (task_id, chat_id, user_id) DO UPDATE SET
                        payload_ref = excluded.payload_ref,
                        created_at  = excluded.created_at,
                        expire_at   = excluded.expire_at,
                        attempts    = 0,
                        last_error  = NULL,
                        delivered_at = NULL,
                        state       = 'pending'
                    """,
                    (
                        task_id,
                        envelope["chat_id"],
                        envelope["initiator_user_id"],
                        payload_ref,
                        now,
                        expires_at,
                    ),
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.resend_pdf",
                    outcome="ok",
                    trace_id=task.get("trace_id"),
                    task_id=task_id,
                    event_id=task.get("event_id"),
                    corpid=task.get("corpid"),
                    chat_id=envelope["chat_id"],
                    user_id=envelope["initiator_user_id"],
                    lane="system",
                    object_type="pending_notify",
                    object_id=task_id,
                    detail={"payload_ref": payload_ref, "ip": ip},
                )
        return {"queued": True, "task_id": task_id, "payload_ref": payload_ref, "expire_at": expires_at}

    # --- 2. 重生成短链 ------------------------------------------------------

    def regenerate_short_link(
        self, task_id: str, *, kind: str = "pdf", actor: str = ARCHIVE_ACTOR, ip: str = ""
    ) -> dict[str, Any]:
        if kind not in BACKFILL_KINDS:
            raise AppError("CONSOLE_BAD_REQUEST", f"不支持的产物类型：{kind}", doc_ref="§2.10", exit_code=2)
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                task = stack.tasks.load(tx, task_id)
            if task["state"] != "SUCCEEDED" or task.get("archive_state") != "ARCHIVED":
                raise AppError(
                    "CONSOLE_LINK_NOT_ALLOWED",
                    "只有已开票且已归档（SUCCEEDED + ARCHIVED）的任务才能生成短链",
                    doc_ref="§2.10",
                )
            rel_path = task.get(f"{kind}_path")
            if not rel_path:
                raise AppError(
                    "CONSOLE_ARTIFACT_MISSING", f"任务没有 {kind} 产物", doc_ref="§2.10"
                )
            root = Path(self.settings.archive_path).resolve()
            target = (root / str(rel_path)).resolve()
            if root not in target.parents and target != root:
                raise AppError("CONSOLE_ARTIFACT_MISSING", "产物路径越出存档根目录", doc_ref="§4.2.5")
            if not target.is_file():
                raise AppError(
                    "CONSOLE_ARTIFACT_MISSING", f"产物文件不存在：{rel_path}", doc_ref="§4.2.5"
                )
            expires_at = iso(plus(self.clock.now(), days=SHORT_LINK_TTL_DAYS))
            with stack.db.transaction() as tx:
                tx.execute(
                    "UPDATE console_short_link SET revoked_at = ?"
                    " WHERE task_id = ? AND kind = ? AND revoked_at IS NULL",
                    (now, task_id, kind),
                )
                code = self._insert_short_link(
                    tx, task_id=task_id, kind=kind, rel_path=str(rel_path),
                    now=now, expires_at=expires_at, actor=actor,
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.regenerate_short_link",
                    outcome="ok",
                    trace_id=task.get("trace_id"),
                    task_id=task_id,
                    event_id=task.get("event_id"),
                    lane="system",
                    object_type="console_short_link",
                    object_id=code,
                    detail={"kind": kind, "rel_path": str(rel_path), "ip": ip},
                )
        return {
            "task_id": task_id,
            "kind": kind,
            "code": code,
            "path": f"/s/{code}",
            "expires_at": expires_at,
        }

    @staticmethod
    def _insert_short_link(
        tx: sqlite3.Connection,
        *,
        task_id: str,
        kind: str,
        rel_path: str,
        now: str,
        expires_at: str,
        actor: str,
    ) -> str:
        for _ in range(5):
            code = secrets.token_urlsafe(9)
            try:
                tx.execute(
                    """
                    INSERT INTO console_short_link
                        (code, task_id, kind, rel_path, created_at, created_by, revoked_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                    """,
                    (code, task_id, kind, rel_path, now, actor, expires_at),
                )
                return code
            except sqlite3.IntegrityError:
                continue
        raise AppError("CONSOLE_CODE_COLLISION", "短链生成冲突，请重试", doc_ref="§2.10")

    # --- 3. UNKNOWN 对账 ----------------------------------------------------

    def reconcile_unknown(
        self,
        task_id: str,
        *,
        conclusion: str,
        evidence: str,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        if conclusion not in ("SUCCEEDED", "FAILED_FINAL"):
            raise AppError(
                "UNKNOWN_MANUAL_ONLY",
                "UNKNOWN 只能落 SUCCEEDED / FAILED_FINAL",
                doc_ref="§3.2.1",
                exit_code=2,
            )
        evidence_text = str(evidence or "").strip()
        if not evidence_text:
            raise AppError(
                "CONSOLE_EVIDENCE_REQUIRED",
                "人工对账必须填依据（税局查询结果/流水号/截图编号）",
                doc_ref="§3.2.1",
                exit_code=2,
            )
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                task = stack.tasks.load(tx, task_id)
            if task["state"] != "UNKNOWN":
                raise AppError(
                    "CONSOLE_RECONCILE_NOT_UNKNOWN",
                    f"任务当前状态 {task['state']}，只有 UNKNOWN 才需要对账落定",
                    doc_ref="§3.2.1",
                )
            updated = stack.pipeline.resolve_unknown(
                task_id, conclusion=conclusion, by=actor, evidence=evidence_text
            )
            with stack.db.transaction() as tx:
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.reconcile_unknown",
                    outcome="ok",
                    trace_id=updated.get("trace_id"),
                    task_id=task_id,
                    event_id=updated.get("event_id"),
                    lane="system",
                    object_type="invoice_task",
                    object_id=task_id,
                    detail={"conclusion": conclusion, "ip": ip},
                )
        return {
            "task_id": task_id,
            "state": updated["state"],
            "terminal_at": updated.get("terminal_at"),
            "reconcile": updated.get("reconcile"),
        }

    # --- 4. 补录 ------------------------------------------------------------

    def backfill(
        self,
        task_id: str,
        artifacts: Mapping[str, bytes],
        *,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        selected: dict[str, bytes] = {}
        for kind, data in artifacts.items():
            if kind not in BACKFILL_KINDS:
                raise AppError(
                    "CONSOLE_BAD_REQUEST", f"不支持的产物类型：{kind}", doc_ref="§2.10", exit_code=2
                )
            if not isinstance(data, (bytes, bytearray)) or not data:
                raise AppError(
                    "CONSOLE_BAD_REQUEST", f"{kind} 内容为空", doc_ref="§2.10", exit_code=2
                )
            if len(data) > BACKFILL_MAX_BYTES:
                raise AppError(
                    "CONSOLE_BAD_REQUEST",
                    f"{kind} 超过 {BACKFILL_MAX_BYTES // (1024 * 1024)}MB 上限",
                    doc_ref="§2.10",
                    exit_code=2,
                )
            selected[kind] = bytes(data)
        if "pdf" not in selected:
            raise AppError(
                "ARCHIVE_PDF_REQUIRED", "补录至少要有 PDF 产物", doc_ref="§4.2.5", exit_code=2
            )

        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                task = stack.tasks.load(tx, task_id)
            if task["state"] != "SUCCEEDED":
                raise AppError(
                    "CONSOLE_BACKFILL_NOT_ALLOWED",
                    f"任务当前状态 {task['state']}，只有 SUCCEEDED 才能补录产物",
                    doc_ref="§2.10",
                )
            if task.get("archive_state") != "PENDING":
                raise AppError(
                    "CONSOLE_BACKFILL_NOT_ALLOWED",
                    f"archive_state={task.get('archive_state')}，已有产物或已冲突，不再补录",
                    doc_ref="§2.10",
                )
            result = stack.archive.archive_task(task_id, selected, by=actor)
            with stack.db.transaction() as tx:
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.backfill",
                    outcome="ok",
                    trace_id=task.get("trace_id"),
                    task_id=task_id,
                    event_id=task.get("event_id"),
                    lane="system",
                    object_type="invoice_task",
                    object_id=task_id,
                    detail={
                        "kinds": sorted(selected),
                        "archive_state": result.archive_state,
                        "ip": ip,
                    },
                )
        return {
            "task_id": task_id,
            "archive_state": result.archive_state,
            "objects": [dict(item) for item in result.objects],
        }


    # --- 5. 会话绑定（群 / 单聊 → 可用开票主体范围）--------------------------

    def chat_binding_save(
        self,
        *,
        chat_type: str,
        chat_id: str | None,
        user_id: str | None,
        org_ids: list[Any],
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """把勾选结果保存为该会话的生效绑定（差量增删，未勾选即解除）。"""
        chat, user = normalize_target(chat_type, chat_id, user_id)
        selected: list[str] = []
        for raw in org_ids or []:
            text = str(raw or "").strip()
            if text and text not in selected:
                selected.append(text)
        if not selected:
            raise AppError(
                "CHAT_BIND_ORG_REQUIRED",
                "请至少勾选一个开票主体；要全部解除请用「清空全部」",
                doc_ref="S7",
                exit_code=2,
            )

        tenant_id = self.settings.tenant_id
        target = f"{chat_type}:{chat or user}"
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                for org_id in selected:
                    org = stack.orgs.get_any(tx, tenant_id, org_id)
                    if org is None:
                        raise AppError(
                            "ORG_NOT_FOUND", f"主体不存在：{org_id}", doc_ref="S7", exit_code=2
                        )
                    if org["status"] != "active":
                        raise AppError(
                            "ORG_INACTIVE",
                            f"主体已停用，不能绑定：{org_id}",
                            doc_ref="S7",
                            exit_code=2,
                        )
                if chat_type == "group":
                    all_row = stack.bindings.find_all(
                        tx, tenant_id, chat_type="group", chat_id=chat, user_id=None
                    )
                    if all_row is not None and all_row["status"] == "active":
                        raise AppError(
                            "CHAT_BIND_SCOPE_CONFLICT",
                            "该群已是全绑定（scope=all）；要改为按主体绑定，请先「清空全部」",
                            doc_ref="S7",
                        )
                rows = stack.bindings.active(
                    tx, tenant_id, chat_type=chat_type, chat_id=chat, user_id=user
                )
                existing = {str(row["org_id"]) for row in rows if row["scope"] == "org"}
                added = [org_id for org_id in selected if org_id not in existing]
                removed = sorted(existing - set(selected))
                for org_id in added:
                    stack.bindings.add_org(
                        tx,
                        tenant_id=tenant_id,
                        chat_type=chat_type,
                        chat_id=chat,
                        user_id=user,
                        org_id=org_id,
                        created_by=actor,
                        now=now,
                    )
                for org_id in removed:
                    stack.bindings.remove_org(
                        tx,
                        tenant_id=tenant_id,
                        chat_type=chat_type,
                        chat_id=chat,
                        user_id=user,
                        org_id=org_id,
                        removed_by=actor,
                        now=now,
                    )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.chat_binding.save",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=target,
                    detail={
                        "chat_type": chat_type,
                        "session_key": chat or user,
                        "selected": selected,
                        "added": added,
                        "removed": removed,
                        "ip": ip,
                    },
                )
                saved = stack.bindings.list(
                    tx,
                    tenant_id,
                    chat_type=chat_type,
                    chat_id=chat or None,
                    user_id=user or None,
                )
        return {
            "chat_type": chat_type,
            "chat_id": chat,
            "user_id": user,
            **self._binding_view(saved),
        }

    def chat_binding_remove(
        self,
        *,
        chat_type: str,
        chat_id: str | None,
        user_id: str | None,
        org_id: str,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """解除单个主体绑定（逻辑停用，历史留痕保留）。"""
        chat, user = normalize_target(chat_type, chat_id, user_id)
        org = str(org_id or "").strip()
        if not org:
            raise AppError(
                "CHAT_BIND_ORG_REQUIRED", "缺少要解除的 org_id", doc_ref="S7", exit_code=2
            )
        tenant_id = self.settings.tenant_id
        target = f"{chat_type}:{chat or user}"
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                stack.bindings.remove_org(
                    tx,
                    tenant_id=tenant_id,
                    chat_type=chat_type,
                    chat_id=chat,
                    user_id=user,
                    org_id=org,
                    removed_by=actor,
                    now=now,
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.chat_binding.remove",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=target,
                    detail={
                        "chat_type": chat_type,
                        "session_key": chat or user,
                        "org_id": org,
                        "ip": ip,
                    },
                )
                saved = stack.bindings.list(
                    tx,
                    tenant_id,
                    chat_type=chat_type,
                    chat_id=chat or None,
                    user_id=user or None,
                )
        return {
            "chat_type": chat_type,
            "chat_id": chat,
            "user_id": user,
            **self._binding_view(saved),
        }

    def chat_binding_clear(
        self,
        *,
        chat_type: str,
        chat_id: str | None,
        user_id: str | None,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """清空该会话的全部绑定（含 scope=all 全绑定），全部走逻辑停用。"""
        chat, user = normalize_target(chat_type, chat_id, user_id)
        tenant_id = self.settings.tenant_id
        target = f"{chat_type}:{chat or user}"
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                rows = stack.bindings.active(
                    tx, tenant_id, chat_type=chat_type, chat_id=chat, user_id=user
                )
                removed_orgs: list[str] = []
                removed_all = False
                for row in rows:
                    if row["scope"] == "all":
                        stack.bindings.remove_all(
                            tx, tenant_id=tenant_id, chat_id=chat, removed_by=actor, now=now
                        )
                        removed_all = True
                    elif row["org_id"]:
                        stack.bindings.remove_org(
                            tx,
                            tenant_id=tenant_id,
                            chat_type=chat_type,
                            chat_id=chat,
                            user_id=user,
                            org_id=str(row["org_id"]),
                            removed_by=actor,
                            now=now,
                        )
                        removed_orgs.append(str(row["org_id"]))
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.chat_binding.clear",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=target,
                    detail={
                        "chat_type": chat_type,
                        "session_key": chat or user,
                        "removed_org_ids": removed_orgs,
                        "removed_scope_all": removed_all,
                        "ip": ip,
                    },
                )
                saved = stack.bindings.list(
                    tx,
                    tenant_id,
                    chat_type=chat_type,
                    chat_id=chat or None,
                    user_id=user or None,
                )
        return {
            "chat_type": chat_type,
            "chat_id": chat,
            "user_id": user,
            "removed_org_ids": removed_orgs,
            "removed_scope_all": removed_all,
            **self._binding_view(saved),
        }

    def chat_binding_scope_all(
        self,
        *,
        chat_type: str,
        chat_id: str | None,
        confirm: bool,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """群聊显式全绑定；必须二次确认，且只允许群聊（内部管理群）。"""
        if str(chat_type or "").strip() != "group":
            raise AppError(
                "CHAT_BIND_ALL_ONLY_GROUP",
                "scope=all 只允许群聊（单聊必须绑定具体主体）",
                doc_ref="S7",
                exit_code=2,
            )
        if confirm is not True:
            raise AppError(
                "CHAT_BIND_ALL_REQUIRES_ADMIN_CONFIRM",
                "全绑定只用于内部管理群：请勾选二次确认后再提交",
                doc_ref="S7",
                exit_code=2,
            )
        chat, _ = normalize_target("group", chat_id, None)
        tenant_id = self.settings.tenant_id
        target = f"group:{chat}"
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                row = stack.bindings.add_all(
                    tx, tenant_id=tenant_id, chat_id=chat, created_by=actor, now=now
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.chat_binding.scope_all",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=target,
                    detail={
                        "scope": "all",
                        "confirmed_internal_admin_group": True,
                        "changed": bool(row.get("changed")),
                        "ip": ip,
                    },
                )
                saved = stack.bindings.list(
                    tx, tenant_id, chat_type="group", chat_id=chat, user_id=None
                )
        return {
            "chat_type": "group",
            "chat_id": chat,
            "user_id": "",
            "changed": bool(row.get("changed")),
            **self._binding_view(saved),
        }

    @staticmethod
    def _binding_view(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
        all_scope = any(row["scope"] == "all" for row in rows)
        return {
            "scope": "all" if all_scope else ("org" if rows else "none"),
            "bindings": [
                {
                    "org_id": str(row["org_id"]),
                    "seller_name": str(row.get("seller_name") or "（主体已停用）"),
                    "is_default": bool(row["is_default"]),
                }
                for row in rows
                if row["scope"] == "org"
            ],
        }

    # --- 6. 单位库（单位 ↔ 会话 双向管理）-------------------------------------

    def describe_cipher(self) -> dict[str, Any]:
        """密码加密方案说明（给页面展示；不含密钥内容与任何密码）。"""
        return self.cipher.describe()

    @staticmethod
    def _org_view(row: Mapping[str, Any]) -> dict[str, Any]:
        status = str(row.get("status") or "inactive")
        return {
            "org_id": str(row["org_id"]),
            "seller_name": str(row.get("seller_name") or ""),
            "seller_tax_no": str(row.get("seller_tax_no") or ""),
            "login_phone": str(row.get("login_phone") or ""),
            "default_invoice_type": row.get("default_invoice_type"),
            "status": status,
            "enabled": status == "active",
            "has_password": bool(row.get("password_cipher")),
            "updated_at": row.get("updated_at"),
        }

    @staticmethod
    def _clean_org_text(value: Any, *, field: str, limit: int, required: bool = False) -> str:
        text = str(value or "").strip()
        if not text:
            if required:
                raise AppError(
                    "ORG_FIELD_REQUIRED", f"{field}不能为空", doc_ref="单位库", exit_code=2
                )
            return ""
        if len(text) > limit:
            raise AppError(
                "ORG_FIELD_TOO_LONG",
                f"{field}超过 {limit} 个字符",
                doc_ref="单位库",
                exit_code=2,
            )
        return text

    def org_save(
        self,
        *,
        org_id: str | None,
        seller_name: Any,
        seller_tax_no: Any,
        login_phone: Any,
        password: Any,
        default_invoice_type: Any,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """新增 / 编辑单位。

        - 新增：税号必填且过 GB 32100 校验，``org_id`` 由税号后 6 位生成；
        - 编辑：税号与 ``org_id`` 不可变（换企业请新增后停用旧的）；
        - 密码：只有非空才重新加密落库，留空表示"不修改"；
        - 审计只写 ``password_changed`` 布尔值，绝不写密码本身。
        """
        name = self._clean_org_text(seller_name, field="企业名称", limit=120, required=True)
        phone = self._clean_org_text(login_phone, field="登录手机号", limit=32)
        password_text = str(password or "")
        if len(password_text) > 256:
            raise AppError(
                "ORG_FIELD_TOO_LONG", "密码超过 256 个字符", doc_ref="单位库", exit_code=2
            )
        target = str(org_id or "").strip()
        cipher_text = self.cipher.encrypt(password_text) if password_text else None
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                if target:
                    existing = stack.orgs.get_any(tx, self.settings.tenant_id, target)
                    if existing is None:
                        raise AppError(
                            "ORG_NOT_FOUND",
                            f"单位不存在：{target}",
                            doc_ref="单位库",
                            exit_code=4,
                        )
                    submitted_tax_no = normalize_tax_no(seller_tax_no)
                    if submitted_tax_no and submitted_tax_no != existing["seller_tax_no"]:
                        raise AppError(
                            "ORG_TAX_NO_IMMUTABLE",
                            "税号是主体唯一标识，不支持修改；换企业请新增单位后停用旧的",
                            doc_ref="单位库",
                            exit_code=2,
                        )
                    row = stack.orgs.update_profile(
                        tx,
                        tenant_id=self.settings.tenant_id,
                        org_id=target,
                        seller_name=name,
                        login_phone=phone,
                        default_invoice_type=str(default_invoice_type or "") or None,
                        now=now,
                    )
                    if cipher_text:
                        row = stack.orgs.set_password(
                            tx,
                            tenant_id=self.settings.tenant_id,
                            org_id=target,
                            password_cipher=cipher_text,
                            now=now,
                        )
                    action = "console.org.update"
                    detail = {
                        "seller_name": name,
                        "login_phone": phone,
                        "password_changed": bool(cipher_text),
                        "ip": ip,
                    }
                else:
                    tax_no = self._clean_org_text(
                        seller_tax_no, field="税号", limit=20, required=True
                    )
                    row = stack.orgs.add(
                        tx,
                        tenant_id=self.settings.tenant_id,
                        seller_name=name,
                        seller_tax_no=tax_no,
                        default_invoice_type=str(default_invoice_type or "") or None,
                        now=now,
                        login_phone=phone,
                        password_cipher=cipher_text,
                    )
                    action = "console.org.reactivate" if row.get("reactivated") else "console.org.add"
                    detail = {
                        "seller_name": name,
                        "login_phone": phone,
                        "password_changed": bool(cipher_text),
                        "ip": ip,
                    }
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action=action,
                    outcome="ok",
                    lane="system",
                    object_type="org_catalog",
                    object_id=str(row["org_id"]),
                    detail=detail,
                )
        return self._org_view(row)

    def org_set_status(
        self,
        *,
        org_id: str,
        status: str,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """启用 / 停用单位；停用不动绑定关系，重新启用后绑定仍然有效。"""
        target = str(org_id or "").strip()
        if not target:
            raise AppError(
                "ORG_ID_REQUIRED", "缺少 org_id", doc_ref="单位库", exit_code=2
            )
        wanted = str(status or "").strip()
        if wanted not in ("active", "inactive"):
            raise AppError(
                "ORG_STATUS_INVALID",
                f"状态只支持 active / inactive，收到 {status!r}",
                doc_ref="单位库",
                exit_code=2,
            )
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                row = stack.orgs.set_status(
                    tx,
                    tenant_id=self.settings.tenant_id,
                    org_id=target,
                    status=wanted,
                    now=now,
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.org.enable" if wanted == "active" else "console.org.disable",
                    outcome="ok",
                    lane="system",
                    object_type="org_catalog",
                    object_id=target,
                    detail={"status": wanted, "changed": bool(row.get("changed")), "ip": ip},
                )
        return self._org_view(row)

    def org_delete(
        self,
        *,
        org_id: str,
        confirm: bool,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """删除单位（物理删除登记行）。

        仍有生效绑定时必须先二次确认：返回 409 ``ORG_HAS_BINDINGS``，文案就是
        「该单位绑定了 N 个会话，确定删除？」；确认后把这些绑定逻辑停用再删行。
        """
        target = str(org_id or "").strip()
        if not target:
            raise AppError(
                "ORG_ID_REQUIRED", "缺少 org_id", doc_ref="单位库", exit_code=2
            )
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                row = stack.orgs.get_any(tx, self.settings.tenant_id, target)
                if row is None:
                    raise AppError(
                        "ORG_NOT_FOUND",
                        f"单位不存在：{target}",
                        doc_ref="单位库",
                        exit_code=4,
                    )
                bound = stack.bindings.count_active_for_org(
                    tx, self.settings.tenant_id, target
                )
                if bound and confirm is not True:
                    raise AppError(
                        "ORG_HAS_BINDINGS",
                        f"该单位绑定了 {bound} 个会话，确定删除？",
                        doc_ref="单位库",
                        detail={"binding_count": bound, "org_id": target},
                    )
                rows = stack.bindings.for_org(
                    tx, self.settings.tenant_id, target, include_disabled=False
                )
                for item in rows:
                    stack.bindings.remove_org(
                        tx,
                        tenant_id=self.settings.tenant_id,
                        chat_type=str(item["chat_type"]),
                        chat_id=str(item["chat_id"] or "") or None,
                        user_id=str(item["user_id"] or "") or None,
                        org_id=target,
                        removed_by=actor,
                        now=now,
                    )
                deleted = stack.orgs.delete(
                    tx, tenant_id=self.settings.tenant_id, org_id=target
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.org.delete",
                    outcome="ok",
                    lane="system",
                    object_type="org_catalog",
                    object_id=target,
                    detail={
                        "seller_name": str(deleted.get("seller_name") or ""),
                        "disabled_bindings": len(rows),
                        "ip": ip,
                    },
                )
        return {
            "org_id": target,
            "deleted": True,
            "disabled_bindings": len(rows),
            "binding_count": bound,
        }

    def org_reveal_password(
        self, *, org_id: str, actor: str = ARCHIVE_ACTOR, ip: str = ""
    ) -> dict[str, Any]:
        """显式解密一次密码（仅回环看板、仅登录态）。

        解密失败是**明确的错误**（409 + 原因），不会返回空串；审计只记"查看过密码"。
        """
        target = str(org_id or "").strip()
        if not target:
            raise AppError(
                "ORG_ID_REQUIRED", "缺少 org_id", doc_ref="单位库", exit_code=2
            )
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                row = stack.orgs.get_any(tx, self.settings.tenant_id, target)
                if row is None:
                    raise AppError(
                        "ORG_NOT_FOUND",
                        f"单位不存在：{target}",
                        doc_ref="单位库",
                        exit_code=4,
                    )
                cipher_text = str(row.get("password_cipher") or "")
            if not cipher_text:
                raise AppError(
                    "ORG_PASSWORD_EMPTY",
                    "该单位还没有保存登录密码；点「编辑」设置后再显示。",
                    doc_ref="单位库",
                )
            plaintext = self.cipher.decrypt(cipher_text)
            now = self._now()
            with stack.db.transaction() as tx:
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.org.password_view",
                    outcome="ok",
                    lane="system",
                    object_type="org_catalog",
                    object_id=target,
                    detail={"ip": ip},
                )
        return {"org_id": target, "password": plaintext}

    def org_bind_sessions(
        self,
        *,
        org_id: str,
        sessions: Any,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """单位库侧的「绑定会话」：一次勾多个群/单聊，差量增删。

        与「会话绑定」页写同一张 ``chat_org_binding``：这里加上的绑定，去会话页
        立刻能看到该单位；这里取消的，会话页同样消失。
        """
        target = str(org_id or "").strip()
        if not target:
            raise AppError(
                "ORG_ID_REQUIRED", "缺少 org_id", doc_ref="单位库", exit_code=2
            )
        if not isinstance(sessions, list):
            raise AppError(
                "ORG_BAD_REQUEST", "sessions 必须是数组", doc_ref="单位库", exit_code=2
            )
        wanted: dict[tuple[str, str], dict[str, str]] = {}
        for raw in sessions:
            if not isinstance(raw, Mapping):
                raise AppError(
                    "ORG_BAD_REQUEST", "sessions 的每一项必须是对象", doc_ref="单位库", exit_code=2
                )
            chat_type = str(raw.get("chat_type") or "").strip()
            chat, user = normalize_target(chat_type, raw.get("chat_id"), raw.get("user_id"))
            key = (chat_type, chat or user)
            wanted[key] = {
                "chat_type": chat_type,
                "chat_id": chat,
                "user_id": user,
                "label": f"{chat_type}:{chat or user}",
            }

        now = self._now()
        added: list[str] = []
        removed: list[str] = []
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                org = stack.orgs.get_any(tx, self.settings.tenant_id, target)
                if org is None:
                    raise AppError(
                        "ORG_NOT_FOUND",
                        f"单位不存在：{target}",
                        doc_ref="单位库",
                        exit_code=4,
                    )
                if org["status"] != "active":
                    raise AppError(
                        "ORG_INACTIVE",
                        "单位已停用，不能绑定会话；请先启用",
                        doc_ref="单位库",
                    )
                for key, item in wanted.items():
                    if key[0] != "group":
                        continue
                    all_row = stack.bindings.find_all(
                        tx,
                        self.settings.tenant_id,
                        chat_type="group",
                        chat_id=item["chat_id"],
                        user_id=None,
                    )
                    if all_row is not None and all_row["status"] == "active":
                        raise AppError(
                            "CHAT_BIND_SCOPE_CONFLICT",
                            f"群 {item['chat_id']} 已是全绑定，不能再单独绑定单位；"
                            "请先到「会话绑定」清空该群的全绑定",
                            doc_ref="单位库",
                        )

                existing_rows = stack.bindings.for_org(
                    tx, self.settings.tenant_id, target, include_disabled=False
                )
                existing: dict[tuple[str, str], Mapping[str, Any]] = {}
                for row in existing_rows:
                    key = (
                        str(row["chat_type"]),
                        str(row["chat_id"] or row["user_id"]),
                    )
                    existing[key] = row

                for key, item in wanted.items():
                    if key in existing:
                        continue
                    stack.bindings.add_org(
                        tx,
                        tenant_id=self.settings.tenant_id,
                        chat_type=item["chat_type"],
                        chat_id=item["chat_id"] or None,
                        user_id=item["user_id"] or None,
                        org_id=target,
                        created_by=actor,
                        now=now,
                    )
                    added.append(item["label"])
                for key, row in existing.items():
                    if key in wanted:
                        continue
                    stack.bindings.remove_org(
                        tx,
                        tenant_id=self.settings.tenant_id,
                        chat_type=str(row["chat_type"]),
                        chat_id=str(row["chat_id"] or "") or None,
                        user_id=str(row["user_id"] or "") or None,
                        org_id=target,
                        removed_by=actor,
                        now=now,
                    )
                    removed.append(f"{row['chat_type']}:{row['chat_id'] or row['user_id']}")

                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.org.bind_sessions",
                    outcome="ok",
                    lane="system",
                    object_type="chat_org_binding",
                    object_id=target,
                    detail={
                        "org_id": target,
                        "added": added,
                        "removed": removed,
                        "ip": ip,
                    },
                )
        return {
            "org_id": target,
            "added": added,
            "removed": removed,
            "bound_count": len(wanted),
        }


    # --- 7. 会话别名（只影响看板展示，不改企微群名）--------------------------

    def chat_alias_set(
        self,
        *,
        chat_type: str,
        chat_id: str | None,
        user_id: str | None,
        alias: str,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """给会话起/改一个本机别名；写入前后值都进审计。"""
        chat, user = normalize_target(chat_type, chat_id, user_id)
        name = normalize_alias(alias)
        tenant_id = self.settings.tenant_id
        session_key = chat or user
        target = f"{chat_type}:{session_key}"
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                before = stack.aliases.get(
                    tx, tenant_id, chat_type=chat_type, chat_id=chat, user_id=user
                )
                stack.aliases.set(
                    tx,
                    tenant_id=tenant_id,
                    chat_type=chat_type,
                    chat_id=chat,
                    user_id=user,
                    alias=name,
                    actor=actor,
                    now=now,
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.chat_alias.set",
                    outcome="ok",
                    lane="system",
                    object_type="chat_alias",
                    object_id=target,
                    detail={
                        "chat_type": chat_type,
                        "session_key": session_key,
                        "alias_before": None if before is None else str(before["alias"]),
                        "alias_after": name,
                        "ip": ip,
                    },
                )
        return {
            "chat_type": chat_type,
            "chat_id": chat,
            "user_id": user,
            "alias": name,
            "alias_before": None if before is None else str(before["alias"]),
        }

    def chat_alias_clear(
        self,
        *,
        chat_type: str,
        chat_id: str | None,
        user_id: str | None,
        actor: str = ARCHIVE_ACTOR,
        ip: str = "",
    ) -> dict[str, Any]:
        """清除别名，恢复「未命名群 / 单聊 · 尾号」的默认展示。"""
        chat, user = normalize_target(chat_type, chat_id, user_id)
        tenant_id = self.settings.tenant_id
        session_key = chat or user
        target = f"{chat_type}:{session_key}"
        now = self._now()
        with self._lock, self._stack() as stack:
            with stack.db.transaction() as tx:
                before = stack.aliases.get(
                    tx, tenant_id, chat_type=chat_type, chat_id=chat, user_id=user
                )
                removed = stack.aliases.clear(
                    tx, tenant_id=tenant_id, chat_type=chat_type, chat_id=chat, user_id=user
                )
                stack.ledger.audit(
                    tx,
                    at=now,
                    actor=actor,
                    action="console.chat_alias.clear",
                    outcome="ok",
                    lane="system",
                    object_type="chat_alias",
                    object_id=target,
                    detail={
                        "chat_type": chat_type,
                        "session_key": session_key,
                        "alias_before": None if before is None else str(before["alias"]),
                        "removed": removed,
                        "ip": ip,
                    },
                )
        return {
            "chat_type": chat_type,
            "chat_id": chat,
            "user_id": user,
            "alias": None,
            "removed": removed,
        }


def decode_base64(text: Any, *, kind: str) -> bytes:
    """补录内容的 base64 解码（严格模式，拒绝空白与非法字符）。"""
    if not isinstance(text, str) or not text:
        raise AppError("CONSOLE_BAD_REQUEST", f"{kind} 缺少 base64 内容", doc_ref="§2.10", exit_code=2)
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AppError(
            "CONSOLE_BAD_REQUEST", f"{kind} 的 base64 内容不合法", doc_ref="§2.10", exit_code=2
        ) from exc
