# 基线说明（重构前历史快照）

> ⚠️ **不要在生产环境部署此基线。**
> 本目录只是「AI 微信自动开票系统」单机版在重构前的**历史快照**，用于对照与追溯。
> 它能开出真票，但同时具备「接收器无鉴权」「凭据明文」「自动代替人工完成税局实名登录」等
> 不可交付的问题（见第五节）。保留它是为了有据可查，不是为了拿去跑业务。

---

## 一、这是什么

| 项 | 内容 |
|---|---|
| 名称 | AI 微信自动开票系统 · 单机版（legacy baseline） |
| 形态 | 一套跑在**个人 Windows 电脑**上的常驻程序，非安装包、非服务、无守护 |
| 链路 | 企业微信群 @机器人 → LangBot(AI 编排) → MCP 开票工具 → 柠檬云官方 CLI → 电子税局 → PDF 回传到群 |
| 目标用户 | 代理记账机构（一家机构代管多家客户企业） |
| 采集时间 | 2026-12-24，取自共享盘 `code-handoff/` 原始交付件 |
| 代码性质 | 业务逻辑**零改动**，仅做敏感值替换（见第四节） |

本目录是**重构的起点证据**：所有已知缺陷都原样保留在代码里，不要在阅读时误认为"已修好"。

---

## 二、目录结构

```
<repo root>
├── invoice-mcp/                     业务层：11 个 MCP 工具（MCP Server 本体）
│   ├── lemoncli_mcp.py              税号校验/金额试算/两阶段开票/历史画像
│   └── relogin_bridge.py            重登桥接（subprocess 隔离，避免阻塞 MCP 进程）
├── code-receiver/                   接码与自动重登
│   ├── receiver.py                  短信接收器，监听 :8001，正则提验证码
│   ├── get_code.py                  取码器（CLI + 可 import 的 wait_for_code）
│   └── auto_relogin.py              Playwright 驱动 Chrome，走完税局实名登录
├── LangBot/plugins/InvoiceFileSender/   文件回传插件（LangBot v4 插件）
│   ├── main.py                      待发队列（TTL 180s）
│   ├── manifest.yaml                插件清单 v0.2.6
│   └── components/
│       ├── events/invoice_reply_listener.{py,yaml}   把 File/Image 挂到最终回复链
│       └── tools/send_invoice_file.{py,yaml}         登记待发文件（白名单目录）
├── README.md                        原单机版运行说明（路径/域名已占位化）
├── README-基线说明.md                本文件
└── .gitignore
```

RAR 内的 3 个 YAML（`manifest.yaml`、`send_invoice_file.yaml`、`invoice_reply_listener.yaml`）
已按原始相对位置放回。**RAR 内的 `__pycache__/` 与 3 个 `.pyc` 未收录**（见第四节）。

---

## 三、功能边界（能做什么 / 不能做什么）

**这条基线真正做到的事**

1. 税号合法性校验（GB 32100 校验位）、含税/不含税/税额试算。
2. 两阶段开票：`lemon_draft_invoice` 出预览（文字 + 票样 PDF）→ 用户确认 → `lemon_confirm_invoice` 真开。
3. 多销售方：从 API Key 绑定企业里选，5 分钟缓存 + 3 秒节流躲 42902 限流。
4. 票开成功后立刻把 PDF/OFD 落到本地（柠檬云返回的是约 1 小时失效的 OSS 预签名链接）。
5. 文件回传：只有「被动回复」一条路，靠 EventListener 覆写 `reply_message_chain` 把文件塞进回复。
6. 登录失效自愈：接码设备收短信 → 本机 8001 → Playwright 自动填码 → 保存 → 重试开票。

**明确做不到 / 没做**

- 不是服务：无进程守护、无开机自启、无健康检查、无升级/回滚机制；进程挂了要人去双击 bat。
- 不是多机构产品：配置散在环境变量、`credentials.local.json`、LangBot 数据库三处，一机一套。
- 无并发设计：官方 CLI 用全局锁串行化，开票是单队列，量大就排队。
- 无审计与对账：没有开票流水表，历史靠扫 workspace 里的 task JSON。
- 红冲、批量开票、客户身份绑定（微信用户 ↔ 企业税号）均未实现。
- 强 Windows 依赖：`DETACHED_PROCESS`、Chrome 固定安装路径、`.bat` 启停。

---

## 四、敏感值替换说明（重构前必读）

原交付件含真实税号、真实本机路径、真实穿透域名、真实发票号。已按扫描报告做**纯字符串替换**，
未改动任何判断分支、参数名、调用顺序。因此下列占位符**必须替换后才能运行**：

| 占位符 | 含义 | 出现位置 | 不替换的后果 |
|---|---|---|---|
| `<USCC>` | 某客户企业统一社会信用代码（18 位） | `code-receiver/auto_relogin.py`（docstring 3 处）、`invoice-mcp/relogin_bridge.py`（`__main__` 默认值） | 仅示例/默认值，替换成任意真实税号即可跑 |
| `<INSTALL_ROOT>` | 部署根目录（原为含中文名的本机绝对路径） | `invoice-mcp/relogin_bridge.py:22`、`LangBot/plugins/InvoiceFileSender/components/tools/send_invoice_file.py:12-13`、`send_invoice_file.yaml:17`、`README.md` 多处 | **会直接失效**：重登子进程找不到脚本；文件白名单目录不匹配，所有发文件请求被拒 |
| `<FRP_HOST>` | 花生壳内网穿透域名 | `README.md`（外网入口、依赖环境） | 仅文档，不影响运行 |
| `<INVOICE_NO>` | 20 位数电发票号码 | `send_invoice_file.yaml:17`（参数示例） | 仅提示词示例，不影响运行 |

**已删除、未入库**：`InvoiceFileSender` 的 3 个 `.pyc` 与对应 `__pycache__/`。反编译/字符串扫描显示
其中硬编码了原部署机的绝对路径，属可识别机构的信息，故整体剔除（源码齐全，无需保留字节码）。

清理口径与逐条位置见同批交付的《敏感信息扫描报告.md》。

---

## 五、已知问题清单（重构时必须逐条处理，不要"顺手修"到基线里）

| # | 问题 | 位置 | 风险 |
|---|---|---|---|
| 1 | **8001 接收器完全无鉴权**：`GET /raw`、`GET /latest`、`GET /code` 任何人可读全部短信验证码；`POST` 任意路径都会被记录 | `code-receiver/receiver.py:31,132-155` | 穿透域名暴露即等于把税局登录验证码公开；攻击者还能伪造短信污染取码 |
| 2 | **凭据明文落盘**：柠檬云账号密码存 `credentials.local.json` | `code-receiver/auto_relogin.py:43,177-187` | 拿到机器即拿到账号；且与 `NMY_PHONE/NMY_PASS` 环境变量双通道，易失配 |
| 3 | **自动重登 = 代替人工完成税局实名认证**：Playwright 驱动真实 Chrome、读短信验证码、点击"验证登录/提交验证/保存" | `code-receiver/auto_relogin.py` 全文 | 合规与责任边界问题（详见重构立项结论），产品化不能原样保留 |
| 4 | **Chrome 以 CDP 9222 常驻且无鉴权**：`--remote-debugging-port=9222` 无 host 限制 | `code-receiver/auto_relogin.py:46-47,98-106` | 同机任意进程可接管浏览器会话、读登录态 cookie |
| 5 | 会话 cookie 只活在 `chrome_profile/` 目录，随目录一起被复制/打包就泄露 | `auto_relogin.py:42`、`.gitignore` 已排除 | 拷机器=拷登录态 |
| 6 | 路径/端口硬编码：`8001`、`9222`、`5300`、Chrome 安装路径、安装根目录 | `receiver.py:31-32`、`auto_relogin.py:46-56`、插件白名单 | 换机器必改代码，装不出来 |
| 7 | 无日志轮转：`received.jsonl` 只按"最多 2000 条"截断，且整文件读写 | `receiver.py:42,198-206` | 磁盘与内存随短信量增长；截断是丢数据而非归档 |
| 8 | 无队列/无退避重试：开票靠阻塞调用 + `sleep 3s` 节流，失败仅提示"等 60 秒" | `lemoncli_mcp.py:37-39,75-100` | 高并发下排队不可控，失败不可观测 |
| 9 | 状态判断靠页面中文文案（"登录有效/验证通过/验证码错误"） | `auto_relogin.py:266-320,617-642` | 前端改一个字，自动化就静默失效 |
| 10 | 无审计留痕：谁在哪个群、为哪家企业、开了多少钱的票，只散落在 task JSON 里 | `lemoncli_mcp.py:872-930` | 事后无法出对账表，也无法追责 |
| 11 | 失败语义混用：限流(42902)、防重复(5 分钟锁)、登录失效共用同一返回结构 | `lemoncli_mcp.py:655-760` | 上层无法区分"该等"还是"该人工介入" |
| 12 | 插件队列跨会话兜底：精确 key 匹配失败就把窗口内所有待发项全发出去 | `LangBot/plugins/InvoiceFileSender/main.py:50-73` | 多会话并发时可能把 A 客户的发票发到 B 会话 |

**部署警示**：以上 12 条里 1、2、3、4 属"一装上就成立的风险"，不是配置能绕开的。
本基线仅可用于**离线阅读与逻辑对照**；任何真实环境（含测试环境的真实税号）都不要落地。

---

## 六、与重构版的关系

- 本基线**不做**功能演进，也不再接受补丁；发现的缺陷请记到重构需求里。
- 重构版必须重新定义并冻结的三件事（基线里是三套各写各的）：
  1. **配置契约**：机构标识、销售方清单、凭据引用方式（不得明文落盘）、端口/路径全部外置；
  2. **日志格式**：统一 JSON 行 + 必备字段（机构、任务号、阶段、结果、耗时、错误码），并支持轮转；
  3. **可观测指标**：开票失败率、登录失效次数、队列积压、接收器连通性——基线一条都没有。
- 基线中可复用的资产：`lemoncli_mcp.py` 的工具语义与两阶段开票流程、`lemon_quote` 的金额算法、
  `receiver.py` 的验证码提取规则、`InvoiceFileSender` 的"登记 + 回复时附加"回传思路。

---

*本文件由交付整理流程生成于 2026-12-24；快照内容此后冻结，不得就地修改。*
