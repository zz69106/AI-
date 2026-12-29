-- 0009_confirm_submit.sql —— 真提交开票所需的留痕列（M2 confirm 增量）
-- 只增列，不改任何既有列与触发器：终态冻结触发器按列白名单比对，
-- 新增列不在其中，因此终态后仍可补写「事后对账证据」（不会被静默改写业务字段）。
-- 注：事务由 app/storage/migrate.py 统一 BEGIN/COMMIT，本文件不再自带事务语句。

-- 提交动作开始时间（进入 SUBMITTING 的同一事务写入；与 created_at / updated_at 分开）
ALTER TABLE invoice_task ADD COLUMN submitted_at TEXT;

-- 最近一次提交的原始回执摘要（已脱敏），结构见 docs/首次真开票操作手册.md
ALTER TABLE invoice_task ADD COLUMN submit_result_json TEXT;
