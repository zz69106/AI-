-- 0002_archive_backup.sql —— S3：存档状态单向 + 备份产物定位 + 健康告警列
-- 只加 DDL，不改 contracts/（契约只增不改）。
--
--   1. invoice_task.archive_state 单向流转：
--      PENDING → ARCHIVED / ARCHIVE_FAILED / CONFLICT；已是终态时再次落盘只能升级为
--      CONFLICT（人工处置冲突），任何情况下都不得回退到 PENDING（S3 要求）。
--   2. archive_object.archive_state 同样的单向约束（对象级留痕同样不可回退）。
--   3. backup_run.artifact_rel_path：备份产物相对路径（相对备份介质根），
--      不存绝对路径；恢复/对账靠它定位产物。
--   4. health_snapshot.alerts_json：磁盘容量等健康告警（§3.6.3）。

ALTER TABLE backup_run ADD COLUMN artifact_rel_path TEXT;
ALTER TABLE health_snapshot ADD COLUMN alerts_json TEXT;

CREATE INDEX ix_backup_run_verify ON backup_run (verify_ok, finished_at);

-- ---------------------------------------------------------------------------
-- 存档状态单向（库级强制，与 app/archive/state.py 同一张表）
-- ---------------------------------------------------------------------------
CREATE TRIGGER trg_task_archive_state_guard
BEFORE UPDATE OF archive_state ON invoice_task
FOR EACH ROW
WHEN NEW.archive_state IS NOT OLD.archive_state
 AND NOT (
        (OLD.archive_state = 'PENDING'
         AND NEW.archive_state IN ('ARCHIVED', 'ARCHIVE_FAILED', 'CONFLICT'))
     OR (OLD.archive_state IN ('ARCHIVED', 'ARCHIVE_FAILED')
         AND NEW.archive_state = 'CONFLICT')
 )
BEGIN
    SELECT RAISE(ABORT, 'INV-ARCHIVE-STATE-ONEWAY: archive_state 只能 PENDING → ARCHIVED/ARCHIVE_FAILED/CONFLICT，终态后只能升级为 CONFLICT');
END;

CREATE TRIGGER trg_archive_object_state_guard
BEFORE UPDATE OF archive_state ON archive_object
FOR EACH ROW
WHEN NEW.archive_state IS NOT OLD.archive_state
 AND NOT (
        (OLD.archive_state = 'PENDING'
         AND NEW.archive_state IN ('ARCHIVED', 'ARCHIVE_FAILED', 'CONFLICT'))
     OR (OLD.archive_state IN ('ARCHIVED', 'ARCHIVE_FAILED')
         AND NEW.archive_state = 'CONFLICT')
 )
BEGIN
    SELECT RAISE(ABORT, 'INV-ARCHIVE-OBJECT-STATE-ONEWAY: archive_object.archive_state 不可回退');
END;
