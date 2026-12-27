-- 0004_chat_binding.sql —— 会话级开票主体范围（群 / 单聊 → 开票主体匹配库）
-- 只加 DDL，不改 contracts/（契约只增不改）。
--
-- 语义边界：
--   * 本表只描述「该会话可以选哪些主体」，是**范围**不是授权；
--     最终可用主体 = 会话范围 C ∩ 用户可开主体 U（U 仍由 org_catalog + staff_org_grant 决定）；
--   * scope='org' 表示绑定具体主体；scope='all' 表示显式全绑定（只允许群聊、由运维显式确认）；
--   * 单聊按 (tenant_id, user_id) 绑定，chat_id 恒为空串；群聊按 (tenant_id, chat_id) 绑定；
--   * 单聊可有多行，is_default=1 时优先自动定主体；
--   * 删除一律逻辑停用（status='disabled'），保留审计痕迹，重新 bind-add 会复用原行。

CREATE TABLE chat_org_binding (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id   TEXT NOT NULL,
    chat_type   TEXT NOT NULL CHECK (chat_type IN ('group', 'single')),
    chat_id     TEXT NOT NULL DEFAULT '',          -- 群聊：企微 chatid；单聊恒为 ''
    user_id     TEXT NOT NULL DEFAULT '',          -- 单聊：企微 userid；群聊恒为 ''
    scope       TEXT NOT NULL CHECK (scope IN ('org', 'all')),
    org_id      TEXT,                              -- scope='all' 时为 NULL
    is_default  INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
    status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'disabled')),
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    disabled_by TEXT,
    disabled_at TEXT,
    updated_at  TEXT NOT NULL,
    CHECK (
        (chat_type = 'group' AND chat_id <> '' AND user_id = '')
        OR (chat_type = 'single' AND chat_id = '' AND user_id <> '')
    ),
    CHECK (
        (scope = 'all' AND org_id IS NULL)
        OR (scope = 'org' AND org_id IS NOT NULL)
    ),
    -- scope=all 只允许群聊（内部管理群），单聊必须绑定具体主体
    CHECK (scope = 'org' OR chat_type = 'group'),
    -- 默认主体只对单聊有意义
    CHECK (is_default = 0 OR (chat_type = 'single' AND scope = 'org')),
    CHECK (status = 'active' OR disabled_at IS NOT NULL)
);

-- 同一会话 × 主体只允许一行（含已停用行；重新绑定走复用/激活，不新增重复行）
CREATE UNIQUE INDEX ux_chat_binding_org
    ON chat_org_binding (tenant_id, chat_type, chat_id, user_id, org_id)
    WHERE org_id IS NOT NULL;

-- 同一群只允许一行 scope=all
CREATE UNIQUE INDEX ux_chat_binding_all
    ON chat_org_binding (tenant_id, chat_id)
    WHERE chat_type = 'group' AND org_id IS NULL;

-- 单聊每人同时只能有一个生效的默认主体
CREATE UNIQUE INDEX ux_chat_binding_single_default
    ON chat_org_binding (tenant_id, user_id)
    WHERE chat_type = 'single' AND is_default = 1 AND status = 'active';

CREATE INDEX ix_chat_binding_group
    ON chat_org_binding (tenant_id, chat_id, status);

CREATE INDEX ix_chat_binding_single
    ON chat_org_binding (tenant_id, user_id, status);
