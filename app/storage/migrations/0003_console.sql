-- 0003_console.sql —— 本机看板（路线图 §2.10）：短链能力 URL
-- 只加 DDL，不改 contracts/（契约只增不改）。
--
-- 看板是独立进程，只读主库；唯一新增的数据是短链码：
--   * 短链码随机不可猜、可撤销、有有效期；
--   * 指向的只是「存档相对路径」，不复制产物、不改 invoice_task；
--   * 重新生成时旧码立即 revoked，历史留痕不删。

CREATE TABLE console_short_link (
    code        TEXT PRIMARY KEY,                 -- 随机 ≥72bit，不可猜
    task_id     TEXT NOT NULL REFERENCES invoice_task (task_id),
    kind        TEXT NOT NULL CHECK (kind IN ('pdf', 'ofd', 'xml')),
    rel_path    TEXT NOT NULL,                    -- 相对 storage.local_archive.path
    created_at  TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    revoked_at  TEXT,
    expires_at  TEXT NOT NULL
);

CREATE INDEX ix_console_short_link_task ON console_short_link (task_id, kind, created_at);
CREATE INDEX ix_console_short_link_expire ON console_short_link (expires_at);
