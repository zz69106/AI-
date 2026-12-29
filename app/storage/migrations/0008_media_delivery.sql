-- ---------------------------------------------------------------------------
-- 8. 企微临时素材缓存（S10 发票文件回传，A 通道）
--
-- 为什么要缓存：uploadMedia 是 init → chunk × N → finish 三步，一次 100KB 的 PDF
-- 也要走三帧；同一张票（task_id + pdf_sha256）重复发送必须复用 media_id。
--
-- media_id 有效期官方注释称 3 天（U4 未真机确认，见 docs/S10-发票文件回传.md），
-- 因此 expires_at 必填：读到过期行即视为未命中，重新上传后覆盖同一主键。
-- ---------------------------------------------------------------------------
CREATE TABLE media_cache (
    task_id     TEXT NOT NULL,
    pdf_sha256  TEXT NOT NULL CHECK (length(pdf_sha256) = 64),
    media_id    TEXT NOT NULL,
    upload_id   TEXT,
    file_name   TEXT NOT NULL,
    file_size   INTEGER NOT NULL CHECK (file_size > 0),
    media_type  TEXT NOT NULL DEFAULT 'file' CHECK (media_type IN ('file', 'image', 'voice', 'video')),
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    PRIMARY KEY (task_id, pdf_sha256)
);

CREATE INDEX ix_media_cache_expire ON media_cache (expires_at);
