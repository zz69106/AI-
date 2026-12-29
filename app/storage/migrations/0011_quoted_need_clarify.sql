-- 0011_quoted_need_clarify.sql —— 状态机 v1.1：QUOTED → NEED_CLARIFY（草稿阶段退回澄清）
--
-- 契约侧的迁移内容记在这里，便于「库结构 ↔ 代码」对账：
--   * contracts/validator.py：ALLOWED_TRANSITIONS["QUOTED"] 由 {DRAFTED, CANCELLED}
--     扩为 {DRAFTED, NEED_CLARIFY, CANCELLED}；
--   * 触发场景：真草稿返回「确定失败」且不可重试（INVALID_ARGUMENT / BUYER_NOT_FOUND）。
--     v1 只能停在 QUOTED + last_error_code —— 人和群里都看不出下一步该补什么；
--   * 迁移事件名 draft_clarify，reason 前缀 draft_incomplete:<错误码>。
--
-- 库结构不需要为这次迁移改任何已有列：
--   * invoice_task.state 的 CHECK 早就包含 NEED_CLARIFY；
--   * trg_task_state_guard 只看「有没有登记 pending 迁移」，与目标状态无关；
--   * 终态冻结触发器按列白名单比对，NEED_CLARIFY 不是终态，不涉及。
--
-- 唯一要补的是索引：退回澄清后，「这个人最近一笔待补充任务」成了热查询
-- （app/gateway/confirm_route.py::_clarify_task：
--   WHERE initiator_user_id = ? AND state = 'NEED_CLARIFY' ORDER BY updated_at DESC LIMIT 1）。
-- 既有 0001 的 ix_task_state_time 是 (tenant_id, state, updated_at)，前缀对不上发起人，
-- 这里补 (initiator_user_id, state, updated_at)。只加索引，不动既有列与触发器，
-- 旧库（0001~0010 已应用）升级即可直接跑，历史停在 QUOTED 的旧任务保持原样、不报错。
--
-- 注：事务由 app/storage/migrate.py 统一 BEGIN/COMMIT，本文件不再自带事务语句。

CREATE INDEX IF NOT EXISTS ix_task_initiator_state_time
    ON invoice_task (initiator_user_id, state, updated_at);
