"""群 / 单聊 → 开票主体解析（纯业务规则，不碰通道）。

解析顺序（唯一口径，不在别处重复实现）：

1. 取会话范围 ``C``：
   - 群聊：``chat_org_binding`` 里 ``(tenant_id, chat_id)`` 的生效行；
   - 单聊：``chat_org_binding`` 里 ``(tenant_id, user_id)`` 的生效行；
   - 有 ``scope='all'`` → ``C`` = 本机构全部 active 主体；
   - 否则 ``C`` = 绑定行里仍 active 的主体。
2. 取用户可开集合 ``U`` = ``org_catalog`` 中 ``OrgRepo.may_select`` 为真的主体；
3. 求交集 ``S = C ∩ U``：
   - ``|S| = 1`` → 自动定主体；
   - ``|S| > 1`` → 需要 1v1 序号选择（群里不列名单）；
   - ``S = ∅`` → 按「无绑定 / 无权限 / 交集空」分别拒绝，**绝不回退到全部主体**。

``C`` 只收窄候选，不授予权限；``scope='all'`` 同样不能绕过 ``U``。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from app.errors import AppError
from app.storage.repo_binding import ChatBindingRepo
from app.storage.repo_org import OrgRepo

#: 解析结果三态
KIND_AUTO = "auto"
KIND_CHOOSE = "choose"
KIND_REJECT = "reject"


@dataclass(frozen=True)
class OrgCandidate:
    org_id: str
    seller_name: str
    is_default: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "seller_name": self.seller_name,
            "is_default": self.is_default,
        }


@dataclass(frozen=True)
class OrgResolution:
    kind: str
    code: str | None = None
    message: str = ""
    candidates: tuple[OrgCandidate, ...] = ()
    scope: str | None = None
    binding_count: int = 0

    @property
    def is_auto(self) -> bool:
        return self.kind == KIND_AUTO

    @property
    def is_choose(self) -> bool:
        return self.kind == KIND_CHOOSE

    @property
    def is_reject(self) -> bool:
        return self.kind == KIND_REJECT

    def as_error(self) -> AppError:
        return AppError(self.code or "CHAT_BIND_UNKNOWN", self.message, doc_ref="S7")

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "code": self.code,
            "message": self.message,
            "scope": self.scope,
            "binding_count": self.binding_count,
            "candidates": [item.as_dict() for item in self.candidates],
        }


class OrgResolver:
    def __init__(self, *, orgs: OrgRepo, bindings: ChatBindingRepo) -> None:
        self.orgs = orgs
        self.bindings = bindings

    def resolve(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        chat_type: str,
        chat_id: str | None,
        user_id: str,
    ) -> OrgResolution:
        rows = self.bindings.active(
            tx,
            tenant_id,
            chat_type=chat_type,
            chat_id=chat_id,
            user_id=user_id,
        )
        if not rows:
            # 用户侧只看到可操作的人话；错误码 CHAT_BIND_NONE 仍写台账，供排查。
            if chat_type == "group":
                message = (
                    "这个群还没有绑定开票主体。请群管理员打开本机看板，"
                    "在「会话绑定」里给这个群勾选可用的开票主体。"
                )
            else:
                message = (
                    "你还没有绑定开票主体。请打开本机看板，"
                    "在「会话绑定」里为你勾选可用的开票主体。"
                )
            return OrgResolution(
                KIND_REJECT,
                "CHAT_BIND_NONE",
                message,
                binding_count=0,
            )

        scope_all = any(row["scope"] == "all" for row in rows)
        active_orgs = {row["org_id"]: row for row in self.orgs.list(tx, tenant_id)}
        if scope_all:
            if not active_orgs:
                return OrgResolution(
                    KIND_REJECT,
                    "CHAT_BIND_NO_ACTIVE_ORG",
                    "本会话是 scope=all 全绑定，但机构没有生效中的开票主体。",
                    scope="all",
                    binding_count=len(rows),
                )
            available = active_orgs
            scope = "all"
        else:
            bound_ids = {row["org_id"] for row in rows if row["scope"] == "org"}
            available = {org_id: active_orgs[org_id] for org_id in bound_ids if org_id in active_orgs}
            scope = "org"
            if not available:
                return OrgResolution(
                    KIND_REJECT,
                    "CHAT_BIND_BINDING_INACTIVE",
                    "本会话绑定的开票主体均已停用，当前没有可用主体。",
                    scope="org",
                    binding_count=len(rows),
                )

        permitted = {
            org_id: row
            for org_id, row in active_orgs.items()
            if self.orgs.may_select(tx, tenant_id, user_id=user_id, org_id=org_id)
        }
        if not permitted:
            return OrgResolution(
                KIND_REJECT,
                "CHAT_BIND_NO_PERMISSION",
                "你当前没有可用的开票主体（未获授权）。请联系管理员授权后再试。",
                scope=scope,
                binding_count=len(rows),
            )

        candidates = [
            OrgCandidate(
                org_id=org_id,
                seller_name=str(available[org_id]["seller_name"]),
                is_default=any(
                    row["org_id"] == org_id and row["is_default"] == 1 for row in rows
                ),
            )
            for org_id in sorted(set(available) & set(permitted))
        ]
        if not candidates:
            return OrgResolution(
                KIND_REJECT,
                "CHAT_BIND_INTERSECTION_EMPTY",
                "本会话绑定的主体与你获授权的主体没有交集，无法开票。",
                scope=scope,
                binding_count=len(rows),
            )

        default = next((item for item in candidates if item.is_default), None)
        if chat_type == "single" and default is not None:
            return OrgResolution(
                KIND_AUTO,
                message=f"已按单聊默认主体自动选择：{default.seller_name}",
                candidates=(default,),
                scope=scope,
                binding_count=len(rows),
            )
        if len(candidates) == 1:
            only = candidates[0]
            return OrgResolution(
                KIND_AUTO,
                message=f"已自动选择开票主体：{only.seller_name}",
                candidates=(only,),
                scope=scope,
                binding_count=len(rows),
            )
        return OrgResolution(
            KIND_CHOOSE,
            message="该会话可开主体不止一家，选项只发给发起人（1v1），不在群内展示。",
            candidates=tuple(candidates),
            scope=scope,
            binding_count=len(rows),
        )
