-- 0010_draft_confirm.sql —— 真实 draft 留痕 + 群内二次确认窗口（M3 增量）
-- 只增列 / 只增表，不动既有列与触发器。
-- 注：事务由 app/storage/migrate.py 统一 BEGIN/COMMIT，本文件不再自带事务语句。

-- 最近一次草稿生成的脱敏摘要（结果分类、校验结论、任务文件路径、入参哈希）。
-- 刻意不入库任务文件正文：那份 JSON 含税号与金额，属本机敏感数据。
ALTER TABLE invoice_task ADD COLUMN draft_result_json TEXT;

-- ---------------------------------------------------------------------------
-- 群内确认的「二次确认」窗口：第一次「确认开票」只上膛，窗口内第二次才真正提交。
-- 一行 = 一个任务当前的上膛记录；兑换口令/税号一律不落这张表。
-- ---------------------------------------------------------------------------
CREATE TABLE confirm_intent (
    task_id    TEXT PRIMARY KEY REFERENCES invoice_task (task_id),
    chat_id    TEXT NOT NULL,
    user_id    TEXT NOT NULL,                       -- 发起人（只认发起人）
    armed_at   TEXT NOT NULL,
    expire_at  TEXT NOT NULL,                       -- 窗口到期即要求重新发起
    attempts   INTEGER NOT NULL DEFAULT 0,          -- 已上膛次数（观测用）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX ix_confirm_intent_expire ON confirm_intent (expire_at);
