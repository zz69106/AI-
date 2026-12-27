# AI 自动开票系统（重构骨架）

一机构一套本机部署的「企微智能机器人 → 薄编排 → 柠檬云 MCP → 电子税务局」自动开票系统。

当前分支在 `feat/s2-intent-slots` 之上接入 **S3 存档与备份**：开票成功后把 PDF/OFD/XML 按年落到本地归档，
`archive_state` 单向流转；备份支持每日增量 + 每周全量，AES-256-GCM 加密、写后回读哈希校验。

- 骨架方案：[docs/骨架方案-v1.md](docs/骨架方案-v1.md)
- S1 真入口与本机验证：[docs/S1-真入口.md](docs/S1-真入口.md)
- S2 意图与槽位：[docs/S2-意图与槽位.md](docs/S2-意图与槽位.md)
- S3 存档与备份：[docs/S3-存档与备份.md](docs/S3-存档与备份.md)
- 契约与校验器：[contracts/README.md](contracts/README.md)
- 库表 DDL：[app/storage/migrations/0001_init.sql](app/storage/migrations/0001_init.sql)
  + [0002_archive_backup.sql](app/storage/migrations/0002_archive_backup.sql)

## 快速开始

```bash
pip install -r requirements.txt

python -m pytest -q tests                            # 185 passed

python -m app.cli init-dev-config --dir var           # 生成开发配置 + 本机签名密钥
python -m app.cli demo --config var/dev.config.json --key-file var/dev.config.key
python -m app.cli health --config var/dev.config.json --key-file var/dev.config.key
python scripts/s3_selftest.py                         # S3 自检（合成数据，独立目录）
```

`demo` 会把一条假消息走完：

```
RECEIVED → PARSED → NEED_ORG →（点选兑换）PARSED → QUOTED → DRAFTED → AWAIT_CONFIRM → 停
```

刻意停在 `AWAIT_CONFIRM`：不自动确认、不伪造 `SUCCEEDED`。柠檬云返回值全部带 `STUB-` 前缀，不会伪装成真实回执。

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
- 单聊 `chatid` 为空是官方协议正常形态，按 `chat_type=single` 走既有"一期只接群聊"策略拒收；
- 只发单帧 `finish=True` 被动回复，不开启流式中间帧；
- 原样保留 `disconnected_event` 语义：同一机器人新连接踢掉旧连接时停止自动重连并退出，避免互踢。

## 骨架没做什么

真实柠檬云调用、恢复/迁移工具、登录与验证码旁路、本机看板——
这些按 [docs/骨架方案-v1.md](docs/骨架方案-v1.md) §6 的 S4–S6 分阶段接入，每阶段都有回退开关。
S3 的恢复后对账只留入口（`app/ops/restore.py`，调用即报未实现）。

## 目录速览

```
app/config     配置验签与 *_ref 凭据
app/domain     状态机（迁移唯一写入口）
app/storage    SQLite 运行库 + 仓储 + 迁移 + 原子写工具
app/gateway    M1 入站守卫、真实长连接入口与被动回复出口
app/orchestrator M2 编排骨架
app/archive    S3 存档：按年布局、task_id 命名、archive_state 单向
app/backup     S3 备份：增量/全量、AES-256-GCM、写后回读校验
app/adapters   M3 适配层（当前为桩）
app/ops        启动闸门、健康快照、恢复对账入口（桩）
scripts/       本机自检脚本（合成数据）
contracts/     五份契约 + validator（唯一真值，骨架只读）
```
