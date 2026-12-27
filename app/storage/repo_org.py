"""机构主体清单与授权（D-13 / §2.6）。

`org_id` 只允许来自点选凭证的兑换结果；清单本身是"能兑换哪些主体"的唯一真值。
骨架只提供读写原语，管理页属 M2/M5；S6 补的是"没有管理页也能维护"的 CLI 入口
（``org-list / org-add / org-disable / grant-*``，见 ``app/cli.py``）。

本模块负责把三条硬规则落地，不靠调用方自觉：

1. ``org_id`` 由税号后 6 位生成（``org-<税号后6位>``，冲突加 ``-2``/``-3``…），
   写入后不可变——本模块**不提供**改 ``org_id`` 的入口（任务侧另有库触发器保护）；
2. 同一机构下税号唯一：重复 ``org-add`` 直接拒绝，不静默覆盖（唯一例外见 :meth:`add`）；
3. 停用只改 ``status``，不删行——历史任务读的是自己的销方快照，不受影响。

授权口径（``staff_org_grant``）：表里**一行都没有**时视为"尚未启用按人授权"，
本机构 active 主体都可选（与 S5 之前的行为一致，避免一上线就把现有部署锁死）；
一旦有过授权记录，即进入严格模式——只有"有效授权（``revoked_at IS NULL``）"的人员
才能选中该主体，撤销后立刻失效（算"有过授权"，不会退回宽松模式）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.domain.tax_no import check_uscc, normalize_tax_no
from app.errors import AppError

#: 与 ``invoice_task.invoice_type`` 的 CHECK 枚举保持一致
INVOICE_TYPES = ("数电普票", "数电专票")
ORG_ID_PREFIX = "org-"
#: ``org_id`` 取税号后几位（稳定可读，人工核对主体时不用反查库）
ORG_ID_TAX_SUFFIX = 6


class OrgRepo:
    def upsert(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        org_id: str,
        seller_name: str,
        seller_tax_no: str,
        default_invoice_type: str | None,
        now: str,
    ) -> None:
        tx.execute(
            """
            INSERT INTO org_catalog
                (tenant_id, org_id, seller_name, seller_tax_no, default_invoice_type, status, updated_at)
            VALUES (?, ?, ?, ?, ?, 'active', ?)
            ON CONFLICT (tenant_id, org_id) DO UPDATE SET
                seller_name = excluded.seller_name,
                seller_tax_no = excluded.seller_tax_no,
                default_invoice_type = excluded.default_invoice_type,
                status = 'active',
                updated_at = excluded.updated_at
            """,
            (tenant_id, org_id, seller_name, seller_tax_no, default_invoice_type, now),
        )

    def get(self, tx: sqlite3.Connection, tenant_id: str, org_id: str) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT * FROM org_catalog WHERE tenant_id = ? AND org_id = ? AND status = 'active'",
            (tenant_id, org_id),
        ).fetchone()
        return None if row is None else dict(row)

    def get_any(self, tx: sqlite3.Connection, tenant_id: str, org_id: str) -> dict[str, Any] | None:
        """不筛状态：停用主体仍要能查出来（展示历史、重新启用、报准确的错）。"""
        row = tx.execute(
            "SELECT * FROM org_catalog WHERE tenant_id = ? AND org_id = ?",
            (tenant_id, org_id),
        ).fetchone()
        return None if row is None else dict(row)

    def catalog(self, tx: sqlite3.Connection, tenant_id: str) -> dict[str, list[str]]:
        """契约校验用的 ``{tenant_id: [org_id, ...]}``（INV-2004 跨机构判定）。"""
        rows = tx.execute(
            "SELECT org_id FROM org_catalog WHERE tenant_id = ? AND status = 'active' ORDER BY org_id",
            (tenant_id,),
        ).fetchall()
        return {tenant_id: [row["org_id"] for row in rows]}

    # --- 主体清单 -------------------------------------------------------------

    def list(
        self, tx: sqlite3.Connection, tenant_id: str, *, include_inactive: bool = False
    ) -> list[dict[str, Any]]:
        """主体清单。

        ``password_cipher`` 只折算成 ``has_password``，密文本身不出仓储层——
        CLI / 页面都不该拿到可以直接解密的材料。
        """
        sql = (
            "SELECT org_id, seller_name, seller_tax_no, status, enabled, default_invoice_type,"
            " login_phone, updated_at,"
            " CASE WHEN password_cipher IS NULL OR password_cipher = '' THEN 0 ELSE 1 END"
            " AS has_password "
            "FROM org_catalog WHERE tenant_id = ?"
        )
        if not include_inactive:
            sql += " AND status = 'active'"
        rows = tx.execute(sql + " ORDER BY org_id", (tenant_id,)).fetchall()
        return [dict(row) for row in rows]

    def find_by_tax_no(
        self, tx: sqlite3.Connection, tenant_id: str, seller_tax_no: str
    ) -> dict[str, Any] | None:
        row = tx.execute(
            "SELECT * FROM org_catalog WHERE tenant_id = ? AND seller_tax_no = ?",
            (tenant_id, normalize_tax_no(seller_tax_no)),
        ).fetchone()
        return None if row is None else dict(row)

    def add(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        seller_name: str,
        seller_tax_no: str,
        default_invoice_type: str | None,
        now: str,
        login_phone: str | None = None,
        password_cipher: str | None = None,
    ) -> dict[str, Any]:
        """新增主体；返回落库行，并带 ``reactivated`` 标记。

        - 税号先规范化（去空白 / 转大写）再过 GB 32100 校验位：不合法直接拒绝；
        - 同税号已存在且 **active** → 拒绝（``ORG_TAX_NO_DUPLICATE``）；
        - 同税号已存在但 **inactive** → 视为同一企业重新接入：只把状态改回 active，
          **复用原 org_id**（``org_id`` 不可变，不能也不该换号）；
        - ``login_phone`` / ``password_cipher`` 为 ``None`` 表示"不动原值"（CLI 旧调用），
          传空串才是明确清空。
        """
        name = str(seller_name or "").strip()
        if not name:
            raise AppError("ORG_NAME_REQUIRED", "主体名称不能为空", exit_code=2)

        tax_no = normalize_tax_no(seller_tax_no)
        valid, message = check_uscc(tax_no)
        if not valid:
            raise AppError(
                "ORG_TAX_NO_INVALID", f"税号未通过 GB 32100 校验：{message}", exit_code=2
            )

        invoice_type = str(default_invoice_type or "").strip() or None
        if invoice_type is not None and invoice_type not in INVOICE_TYPES:
            raise AppError(
                "ORG_INVOICE_TYPE_INVALID",
                f"默认票种只支持 {'/'.join(INVOICE_TYPES)}，收到 {invoice_type!r}",
                exit_code=2,
            )

        existing = self.find_by_tax_no(tx, tenant_id, tax_no)
        if existing is not None:
            if existing["status"] == "active":
                raise AppError(
                    "ORG_TAX_NO_DUPLICATE",
                    f"税号已存在：{existing['org_id']}（{existing['seller_name']}，状态 active），"
                    "拒绝重复添加；改名请走管理页",
                )
            assignments = ["seller_name = ?", "default_invoice_type = ?", "status = 'active'", "updated_at = ?"]
            params: list[Any] = [name, invoice_type, now]
            if login_phone is not None:
                assignments.append("login_phone = ?")
                params.append(str(login_phone).strip())
            if password_cipher is not None:
                assignments.append("password_cipher = ?")
                params.append(str(password_cipher) or None)
            params.extend([tenant_id, existing["org_id"]])
            tx.execute(
                f"UPDATE org_catalog SET {', '.join(assignments)} "
                "WHERE tenant_id = ? AND org_id = ?",
                params,
            )
            row = self.get_any(tx, tenant_id, existing["org_id"]) or {}
            return {**row, "reactivated": True}

        org_id = self._next_org_id(tx, tenant_id, tax_no)
        tx.execute(
            """
            INSERT INTO org_catalog
                (tenant_id, org_id, seller_name, seller_tax_no, default_invoice_type,
                 login_phone, password_cipher, status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                tenant_id,
                org_id,
                name,
                tax_no,
                invoice_type,
                str(login_phone or "").strip(),
                str(password_cipher) if password_cipher else None,
                now,
            ),
        )
        row = self.get_any(tx, tenant_id, org_id) or {}
        return {**row, "reactivated": False}

    def update_profile(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        org_id: str,
        seller_name: str,
        login_phone: str,
        default_invoice_type: str | None,
        now: str,
    ) -> dict[str, Any]:
        """改名称 / 登录手机号 / 默认票种；**税号与 org_id 不改**（两者是主体身份）。

        税号改了就不再是同一家企业：历史任务读的是自己的销方快照，登记关系也会错位，
        所以换企业只能"新增 + 停用旧的"。
        """
        name = str(seller_name or "").strip()
        if not name:
            raise AppError("ORG_NAME_REQUIRED", "主体名称不能为空", exit_code=2)
        invoice_type = str(default_invoice_type or "").strip() or None
        if invoice_type is not None and invoice_type not in INVOICE_TYPES:
            raise AppError(
                "ORG_INVOICE_TYPE_INVALID",
                f"默认票种只支持 {'/'.join(INVOICE_TYPES)}，收到 {invoice_type!r}",
                exit_code=2,
            )
        row = self.get_any(tx, tenant_id, org_id)
        if row is None:
            raise AppError("ORG_NOT_FOUND", f"主体不存在：{org_id}")
        tx.execute(
            """
            UPDATE org_catalog
               SET seller_name = ?, login_phone = ?, default_invoice_type = ?, updated_at = ?
             WHERE tenant_id = ? AND org_id = ?
            """,
            (name, str(login_phone or "").strip(), invoice_type, now, tenant_id, org_id),
        )
        return self.get_any(tx, tenant_id, org_id) or {}

    def set_password(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        org_id: str,
        password_cipher: str | None,
        now: str,
    ) -> dict[str, Any]:
        """只改密码密文；传 ``None`` / 空串表示清空（界面不提供清空入口）。"""
        row = self.get_any(tx, tenant_id, org_id)
        if row is None:
            raise AppError("ORG_NOT_FOUND", f"主体不存在：{org_id}")
        tx.execute(
            "UPDATE org_catalog SET password_cipher = ?, updated_at = ? WHERE tenant_id = ? AND org_id = ?",
            (str(password_cipher) if password_cipher else None, now, tenant_id, org_id),
        )
        return self.get_any(tx, tenant_id, org_id) or {}

    def set_status(
        self, tx: sqlite3.Connection, *, tenant_id: str, org_id: str, status: str, now: str
    ) -> dict[str, Any]:
        """启用 / 停用（幂等）；``status`` 只接受 active / inactive。"""
        if status not in ("active", "inactive"):
            raise AppError(
                "ORG_STATUS_INVALID", f"状态只支持 active / inactive，收到 {status!r}", exit_code=2
            )
        row = self.get_any(tx, tenant_id, org_id)
        if row is None:
            raise AppError("ORG_NOT_FOUND", f"主体不存在：{org_id}")
        if row["status"] == status:
            return {**row, "changed": False}
        tx.execute(
            "UPDATE org_catalog SET status = ?, updated_at = ? WHERE tenant_id = ? AND org_id = ?",
            (status, now, tenant_id, org_id),
        )
        return {**(self.get_any(tx, tenant_id, org_id) or {}), "changed": True}

    def delete(self, tx: sqlite3.Connection, *, tenant_id: str, org_id: str) -> dict[str, Any]:
        """物理删除主体登记（管理动作，不是业务停用）。

        调用方必须先处理 ``chat_org_binding``：本方法只删 ``org_catalog`` 一行，
        否则会留下指向不存在主体的生效绑定。历史任务不受影响——它们读自己的销方快照。
        """
        row = self.get_any(tx, tenant_id, org_id)
        if row is None:
            raise AppError("ORG_NOT_FOUND", f"主体不存在：{org_id}")
        tx.execute("DELETE FROM org_catalog WHERE tenant_id = ? AND org_id = ?", (tenant_id, org_id))
        return row

    def disable(
        self, tx: sqlite3.Connection, *, tenant_id: str, org_id: str, now: str
    ) -> dict[str, Any]:
        """停用主体（不物理删除）；已停用时幂等返回，不改 ``updated_at``。"""
        row = self.get_any(tx, tenant_id, org_id)
        if row is None:
            raise AppError("ORG_NOT_FOUND", f"主体不存在：{org_id}")
        if row["status"] == "inactive":
            return {**row, "changed": False}
        tx.execute(
            "UPDATE org_catalog SET status = 'inactive', updated_at = ? WHERE tenant_id = ? AND org_id = ?",
            (now, tenant_id, org_id),
        )
        return {**(self.get_any(tx, tenant_id, org_id) or {}), "changed": True}

    def _next_org_id(self, tx: sqlite3.Connection, tenant_id: str, tax_no: str) -> str:
        """``org-<税号后6位>``；冲突加序号。已停用的行也占号（历史引用不能指向别人）。"""
        base = f"{ORG_ID_PREFIX}{tax_no[-ORG_ID_TAX_SUFFIX:]}"
        taken = {
            row["org_id"]
            for row in tx.execute("SELECT org_id FROM org_catalog WHERE tenant_id = ?", (tenant_id,))
        }
        if base not in taken:
            return base
        serial = 2
        while f"{base}-{serial}" in taken:
            serial += 1
        return f"{base}-{serial}"

    # --- 按人授权 -------------------------------------------------------------

    def grants_configured(self, tx: sqlite3.Connection, tenant_id: str) -> bool:
        """授权表里是否有任何一行（含已撤销）——决定是否进入"按人授权"严格模式。"""
        return (
            tx.execute(
                "SELECT 1 FROM staff_org_grant WHERE tenant_id = ? LIMIT 1", (tenant_id,)
            ).fetchone()
            is not None
        )

    def has_active_grant(
        self, tx: sqlite3.Connection, tenant_id: str, *, user_id: str, org_id: str
    ) -> bool:
        return (
            tx.execute(
                """
                SELECT 1 FROM staff_org_grant
                 WHERE tenant_id = ? AND user_id = ? AND org_id = ? AND revoked_at IS NULL
                 LIMIT 1
                """,
                (tenant_id, user_id, org_id),
            ).fetchone()
            is not None
        )

    def grant_list(
        self,
        tx: sqlite3.Connection,
        tenant_id: str,
        *,
        user_id: str | None = None,
        include_revoked: bool = False,
    ) -> list[dict[str, Any]]:
        sql = """
            SELECT g.user_id, g.org_id, g.granted_by, g.granted_at, g.revoked_by, g.revoked_at,
                   o.seller_name, o.status AS org_status
              FROM staff_org_grant g
              LEFT JOIN org_catalog o
                     ON o.tenant_id = g.tenant_id AND o.org_id = g.org_id
             WHERE g.tenant_id = ?
        """
        params: list[Any] = [tenant_id]
        if user_id:
            sql += " AND g.user_id = ?"
            params.append(user_id)
        if not include_revoked:
            sql += " AND g.revoked_at IS NULL"
        rows = tx.execute(sql + " ORDER BY g.user_id, g.org_id, g.id", params).fetchall()
        return [dict(row) for row in rows]

    def grant_add(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        user_id: str,
        org_id: str,
        granted_by: str,
        now: str,
    ) -> dict[str, Any]:
        """授权；同一 user × org 重复授权幂等（返回 ``created=False``，不报错、不新增行）。"""
        user = str(user_id or "").strip()
        if not user:
            raise AppError("ORG_USER_REQUIRED", "--user-id 不能为空", exit_code=2)
        org = self.get_any(tx, tenant_id, org_id)
        if org is None:
            raise AppError("ORG_NOT_FOUND", f"主体不存在：{org_id}")
        if org["status"] != "active":
            raise AppError(
                "ORG_INACTIVE", f"主体 {org_id} 已停用，不能授权（已撤销的授权也不会生效）", doc_ref="§2.6"
            )
        if self.has_active_grant(tx, tenant_id, user_id=user, org_id=org_id):
            return {
                "user_id": user,
                "org_id": org_id,
                "created": False,
                "granted_by": granted_by,
                "granted_at": None,
            }
        tx.execute(
            """
            INSERT INTO staff_org_grant (tenant_id, user_id, org_id, granted_by, granted_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (tenant_id, user, org_id, granted_by, now),
        )
        return {
            "user_id": user,
            "org_id": org_id,
            "created": True,
            "granted_by": granted_by,
            "granted_at": now,
        }

    def grant_revoke(
        self,
        tx: sqlite3.Connection,
        *,
        tenant_id: str,
        user_id: str,
        org_id: str,
        revoked_by: str,
        now: str,
    ) -> dict[str, Any]:
        """撤销授权：只置 ``revoked_at/revoked_by``（留痕，不删行），撤销后立刻不可选。"""
        user = str(user_id or "").strip()
        if not user:
            raise AppError("ORG_USER_REQUIRED", "--user-id 不能为空", exit_code=2)
        cursor = tx.execute(
            """
            UPDATE staff_org_grant
               SET revoked_by = ?, revoked_at = ?
             WHERE tenant_id = ? AND user_id = ? AND org_id = ? AND revoked_at IS NULL
            """,
            (revoked_by, now, tenant_id, user, org_id),
        )
        if cursor.rowcount == 0:
            raise AppError("ORG_GRANT_NOT_FOUND", f"{user} 对 {org_id} 没有有效授权")
        return {"user_id": user, "org_id": org_id, "revoked_by": revoked_by, "revoked_at": now}

    # --- 选择判定 -------------------------------------------------------------

    def may_select(self, tx: sqlite3.Connection, tenant_id: str, *, user_id: str, org_id: str) -> bool:
        """``user_id`` 现在能不能把 ``org_id`` 选作开票主体。

        主体必须 active；授权表非空时还必须有有效授权（撤销即失效）。
        停用主体对**历史任务**没有影响：任务读自己的销方快照，不回查清单。
        """
        org = self.get_any(tx, tenant_id, org_id)
        if org is None or org["status"] != "active":
            return False
        if not self.grants_configured(tx, tenant_id):
            return True
        return self.has_active_grant(tx, tenant_id, user_id=user_id, org_id=org_id)
