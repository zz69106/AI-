# AI 自动开票系统（重构骨架）

一机构一套本机部署的「企微智能机器人 → 薄编排 → 柠檬云 MCP → 电子税务局」自动开票系统。

当前分支在 `feat/s3-archive-backup` 之上接入 **S4 真只读工具**：把 S2 的「查客户 / 查税号 / 试算」
三个 stub 换成真柠檬云 CLI，**stub 保留**、按 `lemon.mode` 切换（默认 stub），真提交默认禁用。

S5 在此基础上修「模型有工具却不先查客户」：`_extract` 发现 payload 带了 `buyer_name` /
`buyer_tax_no` 但本轮没有客户事实时，自动补调一次 `search_customer` 再走原有防编造校验
（命中唯一 → 继续；多候选 → `NEED_CLARIFY`；零命中 → 「未查询到该企业信息」；补查失败 → 原样转述）。
详见 [docs/S2-意图与槽位.md](docs/S2-意图与槽位.md) §3.1。
当前分支 `feat/real-draft-group-confirm`：在 M1 骨架 + M2 真提交之上补齐**真实草稿**与**群内确认路由**，
首次真发票的链路段已齐（`lemon.mode` 默认仍是 `stub`，`allow_confirm` 默认仍是 `false`）。

- 骨架方案：[docs/骨架方案-v1.md](docs/骨架方案-v1.md)
- S1 真入口与本机验证：[docs/S1-真入口.md](docs/S1-真入口.md)
- S2 意图与槽位：[docs/S2-意图与槽位.md](docs/S2-意图与槽位.md)
- S3 存档与备份：[docs/S3-存档与备份.md](docs/S3-存档与备份.md)
- S4 真只读工具：[docs/S4-真只读工具.md](docs/S4-真只读工具.md)
- S6 开票主体管理 CLI：[docs/S6-开票主体管理.md](docs/S6-开票主体管理.md)
- S6 本机看板（路线图 §2.10）：[docs/S6-本机看板.md](docs/S6-本机看板.md)
- S7 群 / 单聊 → 开票主体匹配库：[docs/S7-群与单聊主体绑定.md](docs/S7-群与单聊主体绑定.md)
- S8 单聊入口放开（T-6 通过后）：[docs/S8-单聊入口.md](docs/S8-单聊入口.md)
- S9 会话识别与别名（回调没有群名，本机起别名）：[docs/S9-会话识别与别名.md](docs/S9-会话识别与别名.md)
- S10 一键部署方案（安装包 / 启动器 / 配置向导 / 卸载 / 升级回滚）：[docs/S10-一键部署方案.md](docs/S10-一键部署方案.md)
- S10 发票文件回传（A 通道：被动回复带 PDF）：[docs/S10-发票文件回传.md](docs/S10-发票文件回传.md)
- 契约与校验器：[contracts/README.md](contracts/README.md)
- 库表 DDL：[app/storage/migrations/0001_init.sql](app/storage/migrations/0001_init.sql)
  + [0002_archive_backup.sql](app/storage/migrations/0002_archive_backup.sql)
  + [0003_console.sql](app/storage/migrations/0003_console.sql)
  + [0004_chat_binding.sql](app/storage/migrations/0004_chat_binding.sql)
  + [0005_org_credentials.sql](app/storage/migrations/0005_org_credentials.sql)
  + [0006_chat_alias.sql](app/storage/migrations/0006_chat_alias.sql)
  + [0007_chat_last_message.sql](app/storage/migrations/0007_chat_last_message.sql)
- 首票手册（含「群消息 → PDF」完整链路）：[docs/首次真开票操作手册.md](docs/首次真开票操作手册.md)
  + [0008_media_delivery.sql](app/storage/migrations/0008_media_delivery.sql)

## 快速开始

```bash
pip install -r requirements.txt

python -m pytest -q tests                            # 348 passed
python -m pytest -q tests                            # 172 passed
python -m pytest -q tests                            # 381 passed

python -m app.cli init-dev-config --dir var           # 生成开发配置 + 本机签名密钥
python -m app.cli demo --config var/dev.config.json --key-file var/dev.config.key
python -m app.cli demo --config var/dev.config.json --key-file var/dev.config.key --confirm   # 顺带走一遍群内确认路由
python -m app.cli health --config var/dev.config.json --key-file var/dev.config.key
python -m app.cli lemon-health --config var/dev.config.json --key-file var/dev.config.key
python scripts/s3_selftest.py                         # S3 自检（合成数据，独立目录）

# 本机看板（独立进程，只绑 127.0.0.1；口令同时打印并写入 var/console-token.txt）
# 页面含：任务看板 / 待办 / 台账 / 单位库（单位↔会话双向绑定、密码密文存储）/
#         会话绑定（含「最近消息」列）/ 备份健康 / 审计
python -m app.cli serve-console --config var/dev.config.json --key-file var/dev.config.key
# 启动后会自动用默认浏览器打开看板；不想自动打开就加 --no-open-browser
# 终端里不要按 Ctrl+C 复制口令，用鼠标选中后点右键复制（Ctrl+C 会中断看板进程）
# 口令同时写在 var/console-token.txt，每次启动覆盖、仅本机可读
```

## 交付安装包（S10）

```bash
# 组装 Windows 离线安装包（联网拉嵌入式 Python 与 win_amd64 wheel）
python scripts/deploy/build_bundle.py --version 1.0.0
# 产物 dist/AIInvoice-Setup-1.0.0.zip（约 16MB；装完约 40MB）

# 完全离线构建
python scripts/deploy/build_bundle.py --version 1.0.0 \
  --python-zip /path/python-3.13.7-embed-amd64.zip --wheels-dir /path/wheels

# 装好后自检（Windows 上运行）
bin\doctor.cmd            # 等价：python -m app.deploy.doctor --root ... --data-dir ...
```

客户侧只有三步：解压 zip → 双击 `setup.cmd` → 双击桌面「配置向导」填配置，
然后双击「AI 自动开票系统」启动（单实例、自动迁移、拉起长连接与看板、崩溃退避重启）。
安装目录 `%LOCALAPPDATA%\AIInvoice`（仅当前用户、免管理员），数据在 `data\`，
升级与卸载都不删。凭据走 `DpapiSecretProvider`（Windows DPAPI；
非 Windows 降级本机密钥 + AES-256-GCM），库里只存密文。

开发/排障可单独跑：

```bash
python -m app.deploy.wizard --root <安装根> --answers answers.json --force   # 无人值守配置
python -m app.deploy.launcher --root <安装根> --no-open-browser               # 只起进程
python -m app.deploy.doctor --root <安装根> --json                            # 自检（JSON 给诊断包）
```

方案与验收清单：[docs/S10-一键部署方案.md](docs/S10-一键部署方案.md)

S4 的只读工具默认是 stub（`lemon.mode=stub`）。切真实现、只跑到草稿不提交的完整步骤见
[docs/S4-真只读工具.md](docs/S4-真只读工具.md)；本机单工具验证用：

```bash
python -m app.cli lemon-tool --config var/dev.config.json --key-file var/dev.config.key \
  --allow-env-secrets --name search_customer --args '{"query":"某客户企业名称"}'
```

`demo` 会把一条假消息走完：

```
RECEIVED → PARSED → NEED_ORG →（点选兑换）PARSED → QUOTED → DRAFTED → AWAIT_CONFIRM → 停
```

刻意停在 `AWAIT_CONFIRM`：不自动确认、不伪造 `SUCCEEDED`。桩模式返回值全部带 `STUB-` 前缀，不会伪装成真实回执。

## 真实草稿（draft，`lemon.mode=real` 才走真 CLI）

- 槽位（购方 / 金额 / 项目 / 税率 / 主体）→ `draft-input-<task_id>.json` →
  `issue-batch-invoice-info-check --input … --pretty --api-key …`（argv 照搬 legacy）；
- 产出预览与 `task_file`：库里**只存路径与脱敏摘要**（`draft_result`），任务文件正文（含税号/金额）不入库；
- 失败分两类：参数不全 / 客户不存在（确定失败，留在 `QUOTED`，不原地死磕）；
  限流 / CLI 故障（可原样重试）；
- 幂等：入参文件按 `task_id` 固定命名，成功后同一槽位不再调 CLI，不会产出第二份任务文件；
- `lemon.mode=stub`（默认）完全保持原行为：产出 `STUB-D-…`，confirm 稳定拦在 `CONFIRM_NO_TASK_FILE`。

```bash
python -m app.cli draft --config var/dev.config.json --key-file var/dev.config.key --task-id <TASK_ID>
```

## 群内确认路由（发起人 + 二次确认）

- 任务在 `AWAIT_CONFIRM` 时，**发起人**在群里发「确认开票」：
  第一句只上膛（5 分钟窗口，回预览摘要），第二句才真正提交；
- 只认发起人：其他人（哪怕在授权名单里）说同样的话不触发，回复与"没有待确认任务"一致；
- 过期 / 状态不对 / 同群多笔待确认（要求带单号尾号）一律人话拒绝，且**不提交**；
- 成功或失败都在群里回一条人话；全程不回显税号等敏感信息（只有掩码购方名 + 金额 + 单号尾号）。

## S1 真入口（企微长连接）

```bash
# 开发态：机器人 Secret 只经环境变量进入内存，不写配置、不进日志
export INVOICE_SECRET_WECOM_SECRET='***'          # Windows 用 set / $env:
python -m app.cli serve-wecom --config var/dev.config.json --key-file var/dev.config.key --allow-env-secrets
```

启动前先按 [docs/S1-真入口.md](docs/S1-真入口.md) 把 `wecom.agent_id` 换成智能机器人 Bot ID，
并重新签名配置。长连接入口的边界：

- 真实帧 → 扁平帧 → `SessionGateway.ingest`，不绕过契约校验与状态机；
- `msg_ledger` 以 `msgid` 为幂等键，重投只处理一次、只回一条；
- 单聊 `chatid` 为空是官方协议正常形态；S8 起单聊不再拒收，进入正常解析，
  会话键取 `user_id`（见 [docs/S8-单聊入口.md](docs/S8-单聊入口.md)）；
- 只发单帧 `finish=True` 被动回复，不开启流式中间帧；
- 原样保留 `disconnected_event` 语义：同一机器人新连接踢掉旧连接时停止自动重连并退出，避免互踢。

## 骨架没做什么

真实柠檬云开票（draft/confirm）、恢复/迁移工具、登录与验证码旁路——
S4 只接入了三个只读工具（查客户/查税号/试算），草稿与真提交仍在 `LemonStub`，真提交默认禁用；
其余按 [docs/骨架方案-v1.md](docs/骨架方案-v1.md) §6 的 S5–S6 分阶段接入，每阶段都有回退开关。
S3 的恢复后对账只留入口（`app/ops/restore.py`，调用即报未实现）。
本机看板已按 §2.10 落地（[docs/S6-本机看板.md](docs/S6-本机看板.md)），
"重发 PDF"入 `pending_notify` 队列；S10 已补 A 通道投递（cache → uploadMedia 三步 →
被动回复文件，失败入队且不影响任务状态），定时重发 worker 仍属后续阶段。

## 真提交开票（confirm_invoice，默认关闭）

唯一会产生真实发票的动作已接通，但**默认关闭**，三重闸门缺一不可：

1. `config.lemon.allow_confirm` 显式为 `true`（缺省/写错类型一律按关闭）；
2. 任务停在 `AWAIT_CONFIRM`，授权确认人给出明确口令「确认开票」；
3. 幂等锁检查通过（同 `lock_key` 无成功/在途任务、锁未被他人持有）。

```bash
python -m app.cli confirm --config var/dev.config.json --key-file var/dev.config.key \
  --task-id <TASK_ID> --confirmer zhangsan --confirm-token 确认开票
```

结果只会是 `SUCCEEDED` / `FAILED_RETRYABLE` / `UNKNOWN`；超时或无法判定一律 `UNKNOWN`，**禁止自动重试**。
运维命令：`mark-unknown`（提交中卡死兜底）、`reconcile`（UNKNOWN 带证据落定）。

- 首票步骤、观察点与失败对账：[docs/首次真开票操作手册.md](docs/首次真开票操作手册.md)

## 骨架没做什么

真实企微长连接（本分支用的仍是会话接入层）、真实意图解析与试算、备份/恢复/迁移工具、登录与验证码旁路、本机看板——
这些按 [docs/骨架方案-v1.md](docs/骨架方案-v1.md) §6 的 S1–S6 分阶段接入，每阶段都有回退开关。

## 目录速览

```
app/config     配置验签与 *_ref 凭据
app/domain     状态机（迁移唯一写入口）
app/storage    SQLite 运行库 + 仓储 + 迁移 + 原子写工具
app/gateway    M1 入站守卫、真实长连接入口、被动回复出口、S10 文件投递（uploadMedia + media_id 缓存）
app/orchestrator M2 编排骨架
app/archive    S3 存档：按年布局、task_id 命名、archive_state 单向
app/backup     S3 备份：增量/全量、AES-256-GCM、写后回读校验
app/adapters   M3 适配层：只读工具 stub / 真柠檬云 CLI（按 lemon.mode 切换）
app/console    本机看板：回环 HTTP、口令换 cookie、只读查询 + 四个白名单动作
app/ops        启动闸门、健康快照、恢复对账入口（桩）
scripts/       本机自检脚本（合成数据）
app/config     配置验签与 *_ref 凭据（含 lemon.mode / allow_confirm）
app/domain     状态机（迁移唯一写入口 + 非状态留痕 note）
app/storage    SQLite 运行库 + 仓储 + 迁移（含 confirm_intent）
app/gateway    M1 入站守卫、群内确认路由、被动回复出口
app/orchestrator 编排（start → quote → draft → confirm_invoice）
app/adapters   柠檬云适配层（stub 桩 / real CLI：draft + confirm）
app/ops        启动闸门与健康快照
contracts/     五份契约 + validator（唯一真值，骨架只读）
```
