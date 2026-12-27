# AI 自动开票系统（重构骨架）

一机构一套本机部署的「企微智能机器人 → 薄编排 → 柠檬云 MCP → 电子税务局」自动开票系统。

当前分支 `m1-skeleton`：在 M0 五份契约之上落了一版**可运行骨架**（目录、库表、配置与凭据、状态机、最小链路）。

- 骨架方案：[docs/骨架方案-v1.md](docs/骨架方案-v1.md)
- 契约与校验器：[contracts/README.md](contracts/README.md)
- 库表 DDL：[app/storage/migrations/0001_init.sql](app/storage/migrations/0001_init.sql)

## 快速开始

```bash
pip install jsonschema pytest

python -m pytest -q tests                            # 135 passed

python -m app.cli init-dev-config --dir var           # 生成开发配置 + 本机签名密钥
python -m app.cli demo --config var/dev.config.json --key-file var/dev.config.key
python -m app.cli health --config var/dev.config.json --key-file var/dev.config.key
```

`demo` 会把一条假消息走完：

```
RECEIVED → PARSED → NEED_ORG →（点选兑换）PARSED → QUOTED → DRAFTED → AWAIT_CONFIRM → 停
```

刻意停在 `AWAIT_CONFIRM`：不自动确认、不伪造 `SUCCEEDED`。柠檬云返回值全部带 `STUB-` 前缀，不会伪装成真实回执。

## 骨架没做什么

真实企微长连接、真实意图解析、真实柠檬云调用、备份/恢复/迁移工具、登录与验证码旁路、本机看板——
这些按 [docs/骨架方案-v1.md](docs/骨架方案-v1.md) §6 的 S1–S6 分阶段接入，每阶段都有回退开关。

## 目录速览

```
app/config     配置验签与 *_ref 凭据
app/domain     状态机（迁移唯一写入口）
app/storage    SQLite 运行库 + 仓储 + 迁移
app/gateway    M1 入站守卫与被动回复出口
app/orchestrator M2 编排骨架
app/adapters   M3 适配层（当前为桩）
app/ops        启动闸门与健康快照
contracts/     五份契约 + validator（唯一真值，骨架只读）
```
