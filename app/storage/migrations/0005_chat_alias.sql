-- 0005_chat_alias.sql —— 会话别名（只在本机看板使用，不回写企微）
--
-- 背景：企微智能机器人回调帧没有群名 / 成员名（官方字段只有 chatid、
--       chattype、from.userid），真机上 msg_ledger.chat_name / user_name 恒为空，
--       看板只能显示一串 chat_id。本表让运维在本机给会话起一个可辨认的名字。
--
-- 会话口径与 chat_org_binding 一致：群按 chat_id、单聊按 user_id。
-- 边界：别名只影响看板展示，不参与权限、绑定与任何业务判定；
--       清除别名即恢复「未命名群 / 单聊 · 尾号 XXXXXX」的默认展示。

CREATE TABLE chat_alias (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id   TEXT NOT NULL,
    chat_type   TEXT NOT NULL CHECK (chat_type IN ('group', 'single')),
    chat_id     TEXT NOT NULL DEFAULT '',          -- 群聊：企微 chatid；单聊恒为 ''
    user_id     TEXT NOT NULL DEFAULT '',          -- 单聊：企微 userid；群聊恒为 ''
    alias       TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_by  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    CHECK (
        (chat_type = 'group' AND chat_id <> '' AND user_id = '')
        OR (chat_type = 'single' AND chat_id = '' AND user_id <> '')
    ),
    CHECK (length(trim(alias)) > 0)
);

-- 同一会话只允许一个别名（改名走 upsert，不新增重复行）
CREATE UNIQUE INDEX ux_chat_alias_target
    ON chat_alias (tenant_id, chat_type, chat_id, user_id);
