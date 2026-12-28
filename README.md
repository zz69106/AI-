# AI 自动开票系统（重构骨架）

一机构一套本机部署的「企微智能机器人 → 薄编排 → 柠檬云 MCP → 电子税务局」自动开票系统。

当前分支 `feat/real-draft-group-confirm`：在 M1 骨架 + M2 真提交之上补齐**真实草稿**与**群内确认路由**，
首次真发票的链路段已齐（`lemon.mode` 默认仍是 `stub`，`allow_confirm` 默认仍是 `false`）。

- 骨架方案：[docs/骨架方案-v1.md](docs/骨架方案-v1.md)
- 契约与校验器：[contracts/README.md](contracts/README.md)
- 库表 DDL：[app/storage/migrations/0001_init.sql](app/storage/migrations/0001_init.sql)
- 首票手册（含「群消息 → PDF」完整链路）：[docs/首次真开票操作手册.md](docs/首次真开票操作手册.md)

## 快速开始

```bash
pip install jsonschema pytest

python -m pytest -q tests                            # 172 passed

python -m app.cli init-dev-config --dir var           # 生成开发配置 + 本机签名密钥
python -m app.cli demo --config var/dev.config.json --key-file var/dev.config.key
python -m app.cli demo --config var/dev.config.json --key-file var/dev.config.key --confirm   # 顺带走一遍群内确认路由
python -m app.cli health --config var/dev.config.json --key-file var/dev.config.key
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
app/config     配置验签与 *_ref 凭据（含 lemon.mode / allow_confirm）
app/domain     状态机（迁移唯一写入口 + 非状态留痕 note）
app/storage    SQLite 运行库 + 仓储 + 迁移（含 confirm_intent）
app/gateway    M1 入站守卫、群内确认路由、被动回复出口
app/orchestrator 编排（start → quote → draft → confirm_invoice）
app/adapters   柠檬云适配层（stub 桩 / real CLI：draft + confirm）
app/ops        启动闸门与健康快照
contracts/     五份契约 + validator（唯一真值，骨架只读）
```
