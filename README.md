# AI 自动开票系统（重构骨架 · 集成分支）

一机构一套本机部署的「企微智能机器人 → 薄编排 → 柠檬云 MCP → 电子税务局」自动开票系统。
客户在群里说一句话 → 模型确认开票要素 → 预览核对 → 开出真实数电发票 → PDF 同帧发回群。

**当前分支 `feat/integration-main`**：以 S10/S11（一键部署 + 桌面窗口）为基底，把
「真提交开票」「真实草稿 + 群内两段式确认」「发票文件回传」三条线合成一条可交付主干，
并补齐两处已知缺口（`QUOTED → NEED_CLARIFY`、开票成功点接文件投递）。

- `lemon.mode` 默认 `stub`（草稿不碰柠檬云）、**`lemon.allow_confirm` 默认 `false`**（不真开票）；
- 两个开关都得显式打开才可能产生真实发票，闸门逻辑见 [首票手册](docs/首次真开票操作手册.md)。

## 文档

- 骨架方案（状态机、配置、迁移链、集成分支说明）：[docs/骨架方案-v1.md](docs/骨架方案-v1.md)
- 首票手册（含「群消息 → PDF」完整链路）：[docs/首次真开票操作手册.md](docs/首次真开票操作手册.md)
- 契约与校验器：[contracts/README.md](contracts/README.md)
- S1 真入口与本机验证：[docs/S1-真入口.md](docs/S1-真入口.md)
- S2 意图与槽位：[docs/S2-意图与槽位.md](docs/S2-意图与槽位.md)
- S3 存档与备份：[docs/S3-存档与备份.md](docs/S3-存档与备份.md)
- S4 真只读工具：[docs/S4-真只读工具.md](docs/S4-真只读工具.md)
- S6 开票主体管理 CLI：[docs/S6-开票主体管理.md](docs/S6-开票主体管理.md)
- S6 本机看板（路线图 §2.10）：[docs/S6-本机看板.md](docs/S6-本机看板.md)
- S7 群 / 单聊 → 开票主体匹配库：[docs/S7-群与单聊主体绑定.md](docs/S7-群与单聊主体绑定.md)
- S8 单聊入口放开（T-6 通过后）：[docs/S8-单聊入口.md](docs/S8-单聊入口.md)
- S9 会话识别与别名（回调没有群名，本机起别名）：[docs/S9-会话识别与别名.md](docs/S9-会话识别与别名.md)
- S10 一键部署（安装包 / 启动器 / 配置向导 / 卸载 / 升级回滚）：[docs/S10-一键部署方案.md](docs/S10-一键部署方案.md)
- S10 发票文件回传（A 通道：被动回复带 PDF）：[docs/S10-发票文件回传.md](docs/S10-发票文件回传.md)
- S11 桌面窗口（pywebview，WebView2 不可用时回退默认浏览器）：[docs/S11-桌面窗口.md](docs/S11-桌面窗口.md)

## 库表与迁移链

`app/storage/migrations/` 下 11 个迁移，空库一次跑完，旧库只补缺的：

| 版本 | 内容 |
|---|---|
| [0001](app/storage/migrations/0001_init.sql) | 骨架 17 表 + 三个触发器（状态守卫 / 终态冻结 / org 不可变） |
| [0002](app/storage/migrations/0002_archive_backup.sql) | 存档与备份 |
| [0003](app/storage/migrations/0003_console.sql) | 本机看板 |
| [0004](app/storage/migrations/0004_chat_binding.sql) | 群 / 单聊主体绑定 |
| [0005](app/storage/migrations/0005_org_credentials.sql) | 主体凭据 |
| [0006](app/storage/migrations/0006_chat_alias.sql) | 会话别名 |
| [0007](app/storage/migrations/0007_chat_last_message.sql) | 会话最近消息 |
| [0008](app/storage/migrations/0008_media_delivery.sql) | 文件回传：`media_cache` / `pending_notify` |
| [0009](app/storage/migrations/0009_confirm_submit.sql) | 真提交：`submitted_at` / `submit_result_json`（原 `0002`，集成分支重编号） |
| [0010](app/storage/migrations/0010_draft_confirm.sql) | 真草稿 + 群内两段式确认：`draft_result_json` / `confirm_intent`（原 `0003`，重编号） |
| [0011](app/storage/migrations/0011_quoted_need_clarify.sql) | 状态机 v1.1：`QUOTED → NEED_CLARIFY`（只加索引） |

已应用的迁移按校验和比对，改过的迁移文件会被 `ARCH-4004` 拒绝启动（保护，不是故障）。

## 快速开始

```bash
pip install -r requirements.txt

python -m pytest -q                                   # 516 passed

python -m app.cli init-dev-config --dir var           # 生成开发配置 + 本机签名密钥
python -m app.cli demo --config var/dev.config.json --key-file var/dev.config.key --confirm
python -m app.cli health --config var/dev.config.json --key-file var/dev.config.key
python -m app.cli lemon-health --config var/dev.config.json --key-file var/dev.config.key
python scripts/s3_selftest.py                          # S3 自检（合成数据，独立目录）

# 本机看板（独立进程，只绑 127.0.0.1；口令同时打印并写入 var/console-token.txt）
# 页面含：任务看板 / 待办 / 台账 / 单位库（单位↔会话双向绑定、密码密文存储）/
#         会话绑定（含「最近消息」列）/ 备份健康 / 审计
python -m app.cli serve-console --config var/dev.config.json --key-file var/dev.config.key
```

`demo --confirm` 会把一条假消息走完（状态逐步打印，最后停在闸门前）：

```
RECEIVED → PARSED → NEED_ORG →（点选兑换）PARSED → QUOTED → DRAFTED → AWAIT_CONFIRM
        → 群内「确认开票」×2（上膛 → 提交）→ CONFIRM_DISABLED（allow_confirm=false）
        → [投递] 非 SUCCEEDED 不投递
```

刻意停在 `AWAIT_CONFIRM`：不自动确认、不伪造 `SUCCEEDED`、不写假发票号。
桩模式返回值全部带 `STUB-` 前缀，不会伪装成真实回执。

## 交付安装包（S10 + S11）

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
然后双击「AI 自动开票系统」启动（单实例、自动迁移、拉起长连接与看板、崩溃退避重启，默认原生窗口）。
安装目录 `%LOCALAPPDATA%\AIInvoice`（仅当前用户、免管理员），数据在 `data\`，升级与卸载都不删。
凭据走 `DpapiSecretProvider`（Windows DPAPI；非 Windows 降级本机密钥 + AES-256-GCM），库里只存密文。

开发/排障可单独跑：

```bash
python -m app.deploy.wizard --root <安装根> --answers answers.json --force   # 无人值守配置
python -m app.deploy.launcher --root <安装根> --no-open-browser --no-window   # 只起进程
python -m app.deploy.doctor --root <安装根> --json                            # 自检（JSON 给诊断包）
```

## 真实草稿（draft，`lemon.mode=real` 才走真 CLI）

- 槽位（购方 / 金额 / 项目 / 税率 / 主体）→ `draft-input-<task_id>.json` →
  `issue-batch-invoice-info-check --input … --pretty --api-key …`（argv 照搬 legacy）；
- 产出预览与 `task_file`：库里**只存路径与脱敏摘要**（`draft_result`），任务文件正文（含税号/金额）不入库；
- 失败五分类：`DRAFTED` / `INVALID_ARGUMENT` / `BUYER_NOT_FOUND` / `RATE_LIMITED` / `CLI_FAILURE`；
- 前两类是**确定失败**（改口径前重试无意义）→ 退回 `QUOTED → NEED_CLARIFY`，群里给一句人话；
  后两类是环境故障 → 状态不动、可原样重试，输入文件复用同一份；
- `lemon.mode=stub`（默认）完全保持原行为：产出 `STUB-D-…`，confirm 稳定拦在 `CONFIRM_NO_TASK_FILE`。

```bash
python -m app.cli draft --config var/dev.config.json --key-file var/dev.config.key --task-id <TASK_ID>
```

## 群内确认路由（发起人 + 二次确认）

- 任务在 `AWAIT_CONFIRM` 时，**发起人**在群里发「确认开票」：
  第一句只上膛（5 分钟窗口，回预览摘要），第二句才真正提交；
- 只认发起人：其他人（哪怕在授权名单里）说同样的话不触发，回复与"没有待确认任务"一致；
- 过期 / 状态不对 / 同群多笔待确认（要求带单号尾号）一律人话拒绝，且**不提交**；
- 任务已退回 `NEED_CLARIFY`（草稿要素不全、客户不存在）时，确认会得到 `CONFIRM_NEED_CLARIFY` + 该补什么；
- 成功或失败都在群里回一条人话；全程不回显税号等敏感信息（只有掩码购方名 + 金额 + 单号尾号）。

## 真提交开票（confirm_invoice，默认关闭）

唯一会产生真实发票的动作已接通，但**默认关闭**，三重闸门缺一不可：

1. `config.lemon.allow_confirm` 显式为 `true`（缺省 / 写错类型一律按关闭）；
2. 任务停在 `AWAIT_CONFIRM`，授权确认人给出明确口令「确认开票」；
3. 幂等锁检查通过（同 `lock_key` 无成功/在途任务、锁未被他人持有）。

```bash
python -m app.cli confirm --config var/dev.config.json --key-file var/dev.config.key \
  --task-id <TASK_ID> --confirmer zhangsan --confirm-token 确认开票
```

结果只会是 `SUCCEEDED` / `FAILED_RETRYABLE` / `UNKNOWN`；超时或无法判定一律 `UNKNOWN`，**禁止自动重试**。
运维命令：`mark-unknown`（提交中卡死兜底）、`reconcile`（UNKNOWN 带证据落定）。

## 发票文件回传（A 通道）

开票成功点接在真入口（`WeComAibotIngress.process_frame`）：`SUCCEEDED` 且产物落地后

1. 先补一次存档（`archive_state=ARCHIVED`，与看板「重发 PDF」同一口径）；
2. 再走 cache → `uploadMedia` 三步（init / chunk / finish）→ 被动回复文件（`msgtype=file`）；
3. 全程与文本回复共用**同一个 `req_id`**（企微智能机器人只能被动回复）；
4. 投递失败（上传失败 / 窗口过期 / 文件被拒）只写 `pending_notify` + 审计，
   **不改开票结果、不改 `state`、不改 `pdf_sha256`**；哈希与库里 `pdf_sha256` 不一致时拒绝投递。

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
- 单聊 `chatid` 为空是官方协议正常形态；S8 起单聊不再拒收，会话键取 `user_id`；
- 只发单帧 `finish=True` 被动回复，不开启流式中间帧；
- 原样保留 `disconnected_event` 语义：同一机器人新连接踢掉旧连接时停止自动重连并退出，避免互踢。

## 还没做

- 通道 B 文件分发（主动推送）与定时重发 worker：目前失败只入 `pending_notify`，靠看板「重发」；
- 恢复/迁移工具、登录与验证码旁路（S5）、日累计限额；
- `NEED_CLARIFY` 的自动续单：退回后需用户重新发一句完整指令（起新任务），旧任务等超时；
- 真实发票的首票端到端验证：需在 Windows 真机上按 [首票手册](docs/首次真开票操作手册.md) 跑一次。

## 目录速览

```
app/config       配置验签与 *_ref 凭据（含 lemon.mode / allow_confirm）
app/domain       状态机（迁移唯一写入口 + 非状态留痕 note）
app/storage      SQLite 运行库 + 仓储 + 迁移（0001~0011）
app/gateway      入站守卫、真长连接入口、群内确认路由、被动回复出口、文件投递（uploadMedia + media_id 缓存）
app/orchestrator 编排（start → quote → draft → request_confirm → confirm_invoice）
app/adapters     柠檬云适配层：只读 CLI（lemon_cli）/ 写侧 CLI（lemon_write_cli：draft + confirm）/ 桩
app/archive      S3 存档：按年布局、task_id 命名、archive_state 单向
app/backup       S3 备份：增量/全量、AES-256-GCM、写后回读校验
app/console      本机看板：回环 HTTP、口令换 cookie、只读查询 + 四个白名单动作
app/deploy       S10/S11：安装包、启动器、配置向导、doctor、桌面窗口
app/ops          启动闸门、健康快照、恢复对账入口（桩）
scripts/         本机自检脚本与安装包构建（合成数据）
contracts/       五份契约 + validator（唯一真值，骨架只读）
```
