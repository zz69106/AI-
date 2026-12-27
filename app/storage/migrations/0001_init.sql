-- 0001_init.sql —— 本地运行库（SQLite + WAL）骨架
-- 对应《路线图 v3.0》§3.2 / §3.2.1 / §3.6 / §3.7 / §3.8 / §4.2 与五份契约（contracts/*.v1.schema.json）。
-- 约定：
--   * 时间一律 TEXT，ISO-8601 带时区（UTC，`YYYY-MM-DDTHH:MM:SS.sss+00:00`），与契约 timestamp 一致；
--   * 金额一律 INTEGER，单位＝分；禁止浮点元；
--   * 契约里的对象/数组（items / state_history / tool_calls / suspend / reconcile / lifecycle…）落 JSON TEXT，
--     列名统一后缀 `_json`；标量字段一律建独立列，便于查询与约束；
--   * 所有 `state` / `org_id` / 终态列的可写性由触发器强制，不依赖应用自觉（§2.2 验收 10、§3.2.1）。

-- 注：`schema_migrations` 由 app/storage/migrate.py 在跑本脚本前建好并在同一事务里写入版本行，
--     故本文件不再重复建表。

-- ---------------------------------------------------------------------------
-- 1. 入站台账（D-10 身份五元组必落；与会话事件一一对应，幂等键＝event_id）
--    对话正文只允许写在事务车道，对话车道由 app 层只存摘要（D-17）。
-- ---------------------------------------------------------------------------
CREATE TABLE msg_ledger (
    event_id        TEXT PRIMARY KEY,                 -- ＝企微 msgid（§3.1 幂等键）
    trace_id        TEXT NOT NULL,
    corpid          TEXT NOT NULL,
    agent_id        TEXT,
    chat_id         TEXT NOT NULL,
    chat_type       TEXT NOT NULL CHECK (chat_type IN ('group', 'single')),
    chat_name       TEXT,
    user_id         TEXT NOT NULL,
    user_name       TEXT,
    msg_type        TEXT NOT NULL,
    source          TEXT NOT NULL CHECK (source IN ('ws', 'http_callback')),
    idempotency_key TEXT NOT NULL,
    raw_hash        TEXT NOT NULL,                    -- 原始报文 SHA-256（不存原文）
    text            TEXT,                             -- 仅事务车道存指令原文；对话车道为 NULL
    text_sha256     TEXT,
    lane            TEXT CHECK (lane IN ('chat', 'transaction')),
    decision        TEXT NOT NULL CHECK (decision IN ('accepted', 'rejected')),
    decision_code   TEXT,                             -- GW-001 / GW-002 / …（拒收原因）
    task_id         TEXT,                             -- 事务车道关联任务
    reply_state     TEXT NOT NULL DEFAULT 'pending'
                    CHECK (reply_state IN ('pending', 'sent', 'queued', 'skipped')),
    received_at     TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE INDEX ix_msg_ledger_chat_time ON msg_ledger (chat_id, received_at);
CREATE INDEX ix_msg_ledger_task ON msg_ledger (task_id);
CREATE INDEX ix_msg_ledger_lane ON msg_ledger (lane, received_at);

-- ---------------------------------------------------------------------------
-- 2. 开票任务（InvoiceTask v1）
-- ---------------------------------------------------------------------------
CREATE TABLE invoice_task (
    schema_version          TEXT NOT NULL DEFAULT 'invoice_task/1',
    task_id                 TEXT PRIMARY KEY,
    trace_id                TEXT NOT NULL,
    event_id                TEXT NOT NULL UNIQUE,     -- 来源 msgid（§3.2 唯一约束）
    tenant_id               TEXT NOT NULL,

    -- D-10：身份五元组（chat_type / chat_id / user_id / corpid / event_id）
    corpid                  TEXT NOT NULL,
    chat_id                 TEXT NOT NULL,
    chat_type               TEXT NOT NULL CHECK (chat_type IN ('group', 'single')),
    initiator_user_id       TEXT NOT NULL,

    -- 主体（写入即不可变，触发器保护；NEED_ORG 期间为 NULL，seller_* 为空串）
    org_id                  TEXT,
    org_bound_at            TEXT,
    org_source              TEXT CHECK (org_source IN ('private_chat', 'local_page', 'manual')),
    org_pending_json        TEXT,

    seller_name             TEXT NOT NULL DEFAULT '',
    seller_tax_no           TEXT NOT NULL DEFAULT '',
    invoice_type            TEXT NOT NULL CHECK (invoice_type IN ('数电普票', '数电专票')),

    buyer_name              TEXT NOT NULL,
    buyer_tax_no            TEXT NOT NULL,
    buyer_address           TEXT,
    buyer_bank              TEXT,
    buyer_contact           TEXT,
    buyer_source            TEXT NOT NULL CHECK (buyer_source IN ('profile', 'history', 'manual')),

    items_json              TEXT NOT NULL,
    amount_total            INTEGER NOT NULL CHECK (amount_total >= 0),
    tax_total               INTEGER NOT NULL CHECK (tax_total >= 0),
    amount_with_tax         INTEGER NOT NULL CHECK (amount_with_tax >= 0),

    raw_command             TEXT NOT NULL,
    parsed_by               TEXT NOT NULL CHECK (parsed_by IN ('model', 'rule')),
    model_confidence        REAL,
    redact_applied          INTEGER NOT NULL CHECK (redact_applied IN (0, 1)),

    -- 状态机（§3.2.1）：state 只能由状态机经 state_transition 写入
    state                   TEXT NOT NULL CHECK (state IN (
                                'RECEIVED', 'PARSED', 'NEED_CLARIFY', 'NEED_ORG', 'QUOTED',
                                'DRAFTED', 'AWAIT_CONFIRM', 'WAIT_AUTH', 'SUBMITTING',
                                'FAILED_RETRYABLE', 'UNKNOWN', 'SUCCEEDED', 'FAILED_FINAL',
                                'CANCELLED', 'EXPIRED')),
    state_history_json      TEXT NOT NULL,

    lock_key                TEXT,
    lock_owner              TEXT,                     -- 仅展示/追溯：`chat_id`+`user_id`，不参与判定
    duplicate_confirmed     INTEGER NOT NULL DEFAULT 0 CHECK (duplicate_confirmed IN (0, 1)),
    lock_expires_at         TEXT,
    suspend_json            TEXT,
    reconcile_json          TEXT,                     -- UNKNOWN 落定依据（人工对账）
    degraded                INTEGER NOT NULL DEFAULT 0 CHECK (degraded IN (0, 1)),

    quote_id                TEXT,
    quote_result_json       TEXT,

    confirm_mode            TEXT NOT NULL CHECK (confirm_mode IN ('always', 'threshold')),
    confirmed_by            TEXT,
    confirmed_at            TEXT,

    draft_ref               TEXT,                     -- 有 draft_ref 不算已提交
    remote_task_file        TEXT,                     -- 一旦产生即代表提交已发起
    remote_request_id       TEXT,

    invoice_no              TEXT,
    invoice_date            TEXT,
    pdf_path                TEXT,
    ofd_path                TEXT,
    xml_path                TEXT,
    pdf_sha256              TEXT,
    tax_bureau_code         TEXT,
    tax_bureau_msg          TEXT,
    tax_bureau_msg_sha256   TEXT,

    attempt                 INTEGER NOT NULL DEFAULT 0,
    max_attempt             INTEGER NOT NULL DEFAULT 3,
    last_error_code         TEXT,

    model_input_hash        TEXT NOT NULL,
    model_output_hash       TEXT NOT NULL,
    tool_calls_json         TEXT NOT NULL,

    archive_state           TEXT NOT NULL DEFAULT 'PENDING'
                            CHECK (archive_state IN ('PENDING', 'ARCHIVED', 'ARCHIVE_FAILED', 'CONFLICT')),
    lifecycle_json          TEXT,
    lifecycle_history_json  TEXT,

    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL,
    terminal_at             TEXT
);

CREATE INDEX ix_task_state_time ON invoice_task (tenant_id, state, updated_at);
CREATE INDEX ix_task_lock ON invoice_task (lock_key, created_at);
CREATE INDEX ix_task_chat_time ON invoice_task (chat_id, created_at);
CREATE INDEX ix_task_org ON invoice_task (org_id, created_at);
CREATE INDEX ix_task_archive ON invoice_task (archive_state, updated_at);

-- ---------------------------------------------------------------------------
-- 3. 状态迁移留痕（append-only；state 列的唯一写入凭据）
--    applied=0 表示「已登记、待生效」；应用先插本表、再 UPDATE invoice_task.state，
--    AFTER UPDATE 触发器把它置 1。绕过状态机直接改 state → BEFORE 触发器 ABORT。
-- ---------------------------------------------------------------------------
CREATE TABLE state_transition (
    task_id      TEXT NOT NULL REFERENCES invoice_task (task_id),
    seq          INTEGER NOT NULL,
    from_state   TEXT,                                -- 首次落库为 NULL（RECEIVED 起点）
    to_state     TEXT NOT NULL,
    event        TEXT NOT NULL,                       -- parse / need_org / redeem / quote / draft / confirm …
    by           TEXT NOT NULL,                       -- user_id / system / ops
    reason       TEXT,
    evidence_ref TEXT,
    at           TEXT NOT NULL,
    applied      INTEGER NOT NULL DEFAULT 0 CHECK (applied IN (0, 1)),
    PRIMARY KEY (task_id, seq)
);

CREATE INDEX ix_transition_state ON state_transition (to_state, at);

-- ---------------------------------------------------------------------------
-- 4. 主体点选凭证（OrgSelectTicket v1，§3.7）
-- ---------------------------------------------------------------------------
CREATE TABLE org_select_ticket (
    ticket_id           TEXT PRIMARY KEY,             -- 随机 ≥128bit，不可猜
    schema_version      TEXT NOT NULL DEFAULT 'org_select_ticket/1',
    user_id             TEXT NOT NULL,                -- 发起人；兑换时必须一致（代点走 proxy 留痕）
    task_ref            TEXT NOT NULL,                -- task_id 或待建任务临时号
    org_id              TEXT NOT NULL,
    tenant_id           TEXT NOT NULL,
    issued_at           TEXT NOT NULL,
    expire_at           TEXT NOT NULL,                -- TTL ≤ 300 秒
    state               TEXT NOT NULL CHECK (state IN ('issued', 'redeemed', 'revoked', 'expired')),
    issued_by           TEXT NOT NULL,
    redeemed_at         TEXT,
    redeemed_by         TEXT,
    redeem_mode         TEXT CHECK (redeem_mode IN ('self', 'proxy')),
    proxy_reason        TEXT,
    task_digest_json    TEXT NOT NULL,                -- {buyer_name, amount_with_tax, task_ref_tail6}
    source              TEXT NOT NULL CHECK (source IN ('private_chat', 'local_page', 'manual')),
    chat_id_at_issue    TEXT,                         -- 仅审计，不参与校验
    reissue_count       INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    CHECK (state <> 'redeemed' OR (redeemed_at IS NOT NULL AND redeemed_by IS NOT NULL)),
    CHECK (redeem_mode <> 'proxy' OR proxy_reason IS NOT NULL)
);

-- 同一 task_ref 同时只允许一张 issued（§3.7 规则 9）
CREATE UNIQUE INDEX ux_ticket_single_issued ON org_select_ticket (task_ref) WHERE state = 'issued';
CREATE INDEX ix_ticket_user_time ON org_select_ticket (user_id, issued_at);
CREATE INDEX ix_ticket_expire ON org_select_ticket (state, expire_at);

-- ---------------------------------------------------------------------------
-- 5. 防重复锁（5 分钟窗口；lock_key 不含 user_id / chat_id，§3.2.1）
-- ---------------------------------------------------------------------------
CREATE TABLE dedup_lock (
    lock_key     TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL,
    corpid       TEXT NOT NULL,
    org_id       TEXT NOT NULL,
    lock_owner   TEXT NOT NULL,                       -- chat_id + user_id，仅展示
    acquired_at  TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    released_at  TEXT
);

CREATE INDEX ix_dedup_lock_expire ON dedup_lock (expires_at);

-- ---------------------------------------------------------------------------
-- 6. 待通知队列（§3.6.2）
-- ---------------------------------------------------------------------------
CREATE TABLE pending_notify (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    chat_id     TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    payload_ref TEXT NOT NULL,                        -- 已落盘结果的引用，不存正文
    created_at  TEXT NOT NULL,
    expire_at   TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    delivered_at TEXT,
    state       TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'delivered', 'expired')),
    UNIQUE (task_id, chat_id, user_id)
);

CREATE INDEX ix_pending_notify_state ON pending_notify (state, expire_at);

-- ---------------------------------------------------------------------------
-- 7. 存档状态（本地存档＝文件系统，只增不改；入库的只是索引与哈希）
-- ---------------------------------------------------------------------------
CREATE TABLE archive_object (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id       TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('pdf', 'ofd', 'xml', 'receipt', 'other')),
    rel_path      TEXT NOT NULL,                      -- 相对 storage.local_archive.path，含年份目录
    sha256        TEXT,
    bytes         INTEGER CHECK (bytes IS NULL OR bytes >= 0),
    archive_state TEXT NOT NULL
                  CHECK (archive_state IN ('PENDING', 'ARCHIVED', 'ARCHIVE_FAILED', 'CONFLICT')),
    written_at    TEXT,
    verified_at   TEXT,
    UNIQUE (task_id, kind, rel_path)
);

CREATE INDEX ix_archive_state ON archive_object (archive_state, written_at);

-- ---------------------------------------------------------------------------
-- 8. 审计（D-17：只记 msgid + 车道 + 工具分类；不写对话正文；含工具参数与结果摘要）
-- ---------------------------------------------------------------------------
CREATE TABLE audit_event (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    trace_id    TEXT,
    task_id     TEXT,
    event_id    TEXT,
    corpid      TEXT,
    chat_id     TEXT,
    user_id     TEXT,
    lane        TEXT CHECK (lane IN ('chat', 'transaction', 'system')),
    actor       TEXT NOT NULL,                        -- user_id / system / ops
    action      TEXT NOT NULL,                        -- task.create / task.transition / ticket.redeem / …
    object_type TEXT,
    object_id   TEXT,
    outcome     TEXT NOT NULL CHECK (outcome IN ('ok', 'denied', 'error')),
    error_code  TEXT,
    detail_json TEXT                                  -- 已脱敏；不得含对话正文与码值
);

CREATE INDEX ix_audit_task ON audit_event (task_id, at);
CREATE INDEX ix_audit_action ON audit_event (action, at);
CREATE INDEX ix_audit_time ON audit_event (at);

-- ---------------------------------------------------------------------------
-- 9. 备份健康（§4.2.3 / §3.6.3）
-- ---------------------------------------------------------------------------
CREATE TABLE backup_run (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('daily_incremental', 'weekly_full', 'offline_copy')),
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    status          TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed')),
    bytes           INTEGER,
    target_ref      TEXT,                             -- 介质/路径引用，不存绝对路径
    encrypted       INTEGER CHECK (encrypted IN (0, 1)),
    verify_ok       INTEGER CHECK (verify_ok IN (0, 1)),  -- 写后回读校验
    error_code      TEXT,
    artifact_sha256 TEXT
);

CREATE INDEX ix_backup_run_kind ON backup_run (kind, finished_at);

CREATE TABLE health_snapshot (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_at                 TEXT NOT NULL,
    mode                        TEXT NOT NULL CHECK (mode IN ('normal', 'archive_readonly')),
    disk_free_pct               REAL,
    disk_free_bytes_by_volume   TEXT,                 -- JSON：按卷列剩余字节
    integrity_check_at          TEXT,
    integrity_ok                INTEGER CHECK (integrity_ok IN (0, 1)),
    last_backup_at              TEXT,
    backup_age_days             INTEGER,
    consecutive_backup_fail_days INTEGER NOT NULL DEFAULT 0,
    last_offline_copy_at        TEXT,
    last_verified_readable_at   TEXT,
    backup_key_ok               INTEGER CHECK (backup_key_ok IN (0, 1)),
    alert_last_delivered_at     TEXT
);

CREATE INDEX ix_health_snapshot_time ON health_snapshot (snapshot_at);

-- ---------------------------------------------------------------------------
-- 10. 机构主体清单与授权（D-13 / §2.6：权限只维护一张 service_staff × 主体）
-- ---------------------------------------------------------------------------
CREATE TABLE org_catalog (
    tenant_id       TEXT NOT NULL,
    org_id          TEXT NOT NULL,
    seller_name     TEXT NOT NULL,
    seller_tax_no   TEXT NOT NULL,
    default_invoice_type TEXT,
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (tenant_id, org_id)
);

CREATE TABLE staff_org_grant (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id   TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    org_id      TEXT NOT NULL,
    granted_by  TEXT NOT NULL,
    granted_at  TEXT NOT NULL,
    revoked_by  TEXT,
    revoked_at  TEXT,
    CHECK (revoked_at IS NULL OR revoked_by IS NOT NULL)
);

CREATE UNIQUE INDEX ux_staff_org_active
    ON staff_org_grant (tenant_id, user_id, org_id) WHERE revoked_at IS NULL;

-- ---------------------------------------------------------------------------
-- 11. 对话上下文（§3.8：非审计表，读取必须带 user_id）
-- ---------------------------------------------------------------------------
CREATE TABLE conversations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    corpid      TEXT NOT NULL,
    chat_id     TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'tool')),
    content     TEXT,
    tool_calls_json TEXT,
    token_count INTEGER NOT NULL DEFAULT 0,
    lane        TEXT NOT NULL CHECK (lane IN ('chat', 'transaction')),
    task_ref    TEXT,
    msgid       TEXT,
    is_summary  INTEGER NOT NULL DEFAULT 0 CHECK (is_summary IN (0, 1)),
    created_at  TEXT NOT NULL
);

CREATE INDEX ix_conversations_scope ON conversations (corpid, chat_id, user_id, created_at);
CREATE INDEX ix_conversations_task ON conversations (task_ref);

-- ---------------------------------------------------------------------------
-- 12. 配置变更审批留痕（§3.4 security.config_approval）
-- ---------------------------------------------------------------------------
CREATE TABLE config_change (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          TEXT NOT NULL,
    field       TEXT NOT NULL,
    before_json TEXT,
    after_json  TEXT,
    reason      TEXT,
    approved_by TEXT NOT NULL,
    approver_ids_json TEXT
);

-- ---------------------------------------------------------------------------
-- 13. 登录态快照（AuthState v1；只存快照，不存 cookie）
-- ---------------------------------------------------------------------------
CREATE TABLE auth_state_snapshot (
    provider            TEXT PRIMARY KEY CHECK (provider IN ('lemon', 'etax', 'both')),
    state               TEXT NOT NULL CHECK (state IN ('VALID', 'EXPIRING', 'INVALID', 'RELOCKING', 'BLOCKED')),
    session_id          TEXT NOT NULL,
    chrome_profile_id   TEXT NOT NULL,
    cdp_port            INTEGER NOT NULL CHECK (cdp_port = 9222),
    payload_json        TEXT NOT NULL,                -- 整份 AuthState（不含 cookie / 码值）
    updated_at          TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 14. 运行开关（回退用：接单 / 冻结重发 / LangBot 回退）
-- ---------------------------------------------------------------------------
CREATE TABLE runtime_flag (
    name        TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    updated_by  TEXT NOT NULL
);

INSERT INTO runtime_flag (name, value, updated_at, updated_by) VALUES
    ('accept_new_orders', '1', '1970-01-01T00:00:00.000+00:00', 'migration'),
    ('freeze_resend',     '0', '1970-01-01T00:00:00.000+00:00', 'migration'),
    ('backup_enforced',   '0', '1970-01-01T00:00:00.000+00:00', 'migration'),
    ('orchestrator',      'native', '1970-01-01T00:00:00.000+00:00', 'migration');

-- ---------------------------------------------------------------------------
-- 15. 列级强制：state 只读、org_id 不可变、终态列冻结（§2.2 验收 10 / §3.2.1）
-- ---------------------------------------------------------------------------
CREATE TRIGGER trg_task_state_guard
BEFORE UPDATE OF state ON invoice_task
FOR EACH ROW
WHEN NEW.state IS NOT OLD.state
 AND NOT EXISTS (
    SELECT 1
      FROM state_transition t
     WHERE t.task_id = NEW.task_id
       AND t.from_state IS OLD.state
       AND t.to_state = NEW.state
       AND t.applied = 0
       AND t.seq = (SELECT MAX(seq) FROM state_transition WHERE task_id = NEW.task_id)
 )
BEGIN
    SELECT RAISE(ABORT, 'INV-STATE-GUARD: state 只能由状态机写入');
END;

CREATE TRIGGER trg_task_state_apply
AFTER UPDATE OF state ON invoice_task
FOR EACH ROW
WHEN NEW.state IS NOT OLD.state
BEGIN
    UPDATE state_transition
       SET applied = 1
     WHERE task_id = NEW.task_id
       AND from_state IS OLD.state
       AND to_state = NEW.state
       AND applied = 0;
END;

CREATE TRIGGER trg_task_org_immutable
BEFORE UPDATE OF org_id, org_bound_at, org_source ON invoice_task
FOR EACH ROW
WHEN OLD.org_id IS NOT NULL
 AND (NEW.org_id IS NOT OLD.org_id
   OR NEW.org_bound_at IS NOT OLD.org_bound_at
   OR NEW.org_source IS NOT OLD.org_source)
BEGIN
    SELECT RAISE(ABORT, 'INV-ORG-IMMUTABLE: org_id 写入即不可变，换主体只能整单作废重开');
END;

CREATE TRIGGER trg_task_terminal_freeze
BEFORE UPDATE ON invoice_task
FOR EACH ROW
WHEN OLD.terminal_at IS NOT NULL
 AND NOT (
       NEW.schema_version   IS OLD.schema_version
   AND NEW.task_id          IS OLD.task_id
   AND NEW.trace_id         IS OLD.trace_id
   AND NEW.event_id         IS OLD.event_id
   AND NEW.tenant_id        IS OLD.tenant_id
   AND NEW.corpid           IS OLD.corpid
   AND NEW.chat_id          IS OLD.chat_id
   AND NEW.chat_type        IS OLD.chat_type
   AND NEW.initiator_user_id IS OLD.initiator_user_id
   AND NEW.org_id           IS OLD.org_id
   AND NEW.org_bound_at     IS OLD.org_bound_at
   AND NEW.org_source       IS OLD.org_source
   AND NEW.org_pending_json IS OLD.org_pending_json
   AND NEW.seller_name      IS OLD.seller_name
   AND NEW.seller_tax_no    IS OLD.seller_tax_no
   AND NEW.invoice_type     IS OLD.invoice_type
   AND NEW.buyer_name       IS OLD.buyer_name
   AND NEW.buyer_tax_no     IS OLD.buyer_tax_no
   AND NEW.buyer_address    IS OLD.buyer_address
   AND NEW.buyer_bank       IS OLD.buyer_bank
   AND NEW.buyer_contact    IS OLD.buyer_contact
   AND NEW.buyer_source     IS OLD.buyer_source
   AND NEW.items_json       IS OLD.items_json
   AND NEW.amount_total     IS OLD.amount_total
   AND NEW.tax_total        IS OLD.tax_total
   AND NEW.amount_with_tax  IS OLD.amount_with_tax
   AND NEW.raw_command      IS OLD.raw_command
   AND NEW.parsed_by        IS OLD.parsed_by
   AND NEW.model_confidence IS OLD.model_confidence
   AND NEW.redact_applied   IS OLD.redact_applied
   AND NEW.state            IS OLD.state
   AND NEW.state_history_json IS OLD.state_history_json
   AND NEW.lock_key         IS OLD.lock_key
   AND NEW.lock_owner       IS OLD.lock_owner
   AND NEW.duplicate_confirmed IS OLD.duplicate_confirmed
   AND NEW.lock_expires_at  IS OLD.lock_expires_at
   AND NEW.suspend_json     IS OLD.suspend_json
   AND NEW.degraded         IS OLD.degraded
   AND NEW.quote_id         IS OLD.quote_id
   AND NEW.quote_result_json IS OLD.quote_result_json
   AND NEW.confirm_mode     IS OLD.confirm_mode
   AND NEW.confirmed_by     IS OLD.confirmed_by
   AND NEW.confirmed_at     IS OLD.confirmed_at
   AND NEW.draft_ref        IS OLD.draft_ref
   AND NEW.remote_task_file IS OLD.remote_task_file
   AND NEW.remote_request_id IS OLD.remote_request_id
   AND NEW.attempt          IS OLD.attempt
   AND NEW.max_attempt      IS OLD.max_attempt
   AND NEW.last_error_code  IS OLD.last_error_code
   AND NEW.model_input_hash IS OLD.model_input_hash
   AND NEW.model_output_hash IS OLD.model_output_hash
   AND NEW.tool_calls_json  IS OLD.tool_calls_json
   AND NEW.terminal_at      IS OLD.terminal_at
 )
BEGIN
    SELECT RAISE(ABORT, 'INV-TERMINAL-FIELD-LOCKED: 终态后只允许写 §2.2 验收 10 的封闭列');
END;
