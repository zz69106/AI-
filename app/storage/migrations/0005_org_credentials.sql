-- 0005_org_credentials.sql —— 单位库：登录手机号、密码密文、启用状态
-- 只加列，不改既有列语义；契约只增不改。
--
-- 设计取舍：
--   * ``status``（active / inactive）仍是启停的唯一真值；``enabled`` 用 VIRTUAL 生成列
--     派生出来，只读、不落盘，界面可以直接当布尔值用，也不会出现"两套开关打架"；
--   * ``password_cipher`` 只存密文（Windows DPAPI 或非 Windows 的本机密钥文件方案），
--     明文不入库、不进审计、不进日志；空串/NULL 表示尚未保存密码；
--   * ``login_phone`` 是登录柠檬云/电子税务局用的手机号，属于本机看板可见信息，
--     但不会进入任何对外回复。
--
-- 迁移只做 ALTER TABLE ADD COLUMN，旧库里已有主体默认手机号为空、密码未设置、状态不变。

ALTER TABLE org_catalog ADD COLUMN login_phone TEXT NOT NULL DEFAULT '';

ALTER TABLE org_catalog ADD COLUMN password_cipher TEXT;

ALTER TABLE org_catalog ADD COLUMN enabled INTEGER
    GENERATED ALWAYS AS (CASE WHEN status = 'active' THEN 1 ELSE 0 END) VIRTUAL;
