-- 0007_chat_last_message.sql —— 会话最近一条消息（看板展示用）
--
-- 为什么需要它：msg_ledger 对闲聊 / 被拒消息只存摘要不存正文（D-17），
-- 看板「最近消息」列因此显示「（暂无消息）」，用户「往群里发单位名认群」的用法失效。
--
-- 明确边界（写在这里，也写进 docs/S9-会话识别与别名.md）：
--   * 这不是审计：不写 audit_event，不承担追溯职责；
--   * 不进模型上下文，不参与任何业务决策；
--   * 只用于看板展示「这个群最后说了句什么」；
--   * 每个会话只保留最新一条：唯一索引 + received_at 条件 upsert，历史不保留；
--   * 正文先打码（疑似税号 / 手机号 / 身份证）再截断到前 40 个字，
--     库里不沉淀明文隐私；truncated=1 表示原文更长，仅用于界面加省略号。

CREATE TABLE chat_last_message (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id   TEXT NOT NULL,
    chat_type   TEXT NOT NULL CHECK (chat_type IN ('group', 'single')),
    chat_id     TEXT NOT NULL DEFAULT '',          -- 群聊：企微 chatid；单聊恒为 ''
    user_id     TEXT NOT NULL DEFAULT '',          -- 单聊：企微 userid；群聊恒为 ''
    msg_type    TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',          -- 已打码、已截断的前 40 个字
    truncated   INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    received_at TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    CHECK (
        (chat_type = 'group' AND chat_id <> '' AND user_id = '')
        OR (chat_type = 'single' AND chat_id = '' AND user_id <> '')
    )
);

-- 同一会话只保留一行：新消息覆盖旧消息，历史不保留。
CREATE UNIQUE INDEX ux_chat_last_message_session
    ON chat_last_message (tenant_id, chat_type, chat_id, user_id);
