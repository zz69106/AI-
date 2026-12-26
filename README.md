# AI 微信自动开票系统

一个跑在个人电脑上的开票助手：**客户在微信群里说一句话 → AI 确认开票要素 → 自动开出真实数电发票 → 把 PDF 发回群里。**

面向代理记账机构场景，一家机构可以管理数百家客户企业的开票。

---

## 一、它能做什么

```
客户 @机器人 说「给XX公司开1000块技术服务费」
    ↓
AI 调工具查销售方候选 → 让客户确认用哪家企业
    ↓
校验双方税号、试算税额
    ↓
生成发票预览（文字 + 票样 PDF）发给客户核对
    ↓
客户回复「确认开票」
    ↓
真票开出（数电发票），PDF/OFD 下载到本地
    ↓
通过企业微信把 PDF 发回群里
```

**而且登录失效会自动修复：**

```
开票时发现某家企业的电子税局登录过期
    ↓
自动打开柠檬云 → 找到那家企业 → 点「验证登录」
    ↓
税局发短信 → 接码设备收到 → 转发到本机
    ↓
自动提取验证码 → 填入 → 提交验证 → 保存
    ↓
自动重试开票
```

全程无需人工介入。

---

## 二、整体架构

```
┌──────────────────────────────────────────────────────────────┐
│  ① 微信入口      企业微信智能机器人（WebSocket 长连接）          │
└────────────────────────────┬─────────────────────────────────┘
                             │
┌────────────────────────────▼─────────────────────────────────┐
│  ② LangBot       消息路由、AI 编排、插件管理                    │
│                   + DeepSeek 模型                               │
└────────────────────────────┬─────────────────────────────────┘
                             │ MCP 协议（stdio）
┌────────────────────────────▼─────────────────────────────────┐
│  ③ lemoncli MCP  11 个开票工具（业务规则都在这一层）             │
│                   税号校验 / 金额试算 / 两阶段开票 / 历史画像     │
└────────────────────────────┬─────────────────────────────────┘
                             │ 子进程
┌────────────────────────────▼─────────────────────────────────┐
│  ④ 柠檬云 CLI    官方「全场景开票」Skill                        │
│                   skill-launcher.exe → invoice-assistant.exe   │
│                   REST: openapi.nmy.cn/api/v1/skill            │
└────────────────────────────┬─────────────────────────────────┘
                             │ HTTPS
┌────────────────────────────▼─────────────────────────────────┐
│  ⑤ 电子税务局    数电发票平台（真账本）                          │
└──────────────────────────────────────────────────────────────┘

【文件回传支线】
开票成功 → 下载 PDF 到本地 → InvoiceFileSender 插件
        → EventListener 把 File 追加到回复消息链 → 发回微信

【自动重登支线】
开票返回「登录失效」 → relogin_bridge → auto_relogin.py
        → 常驻 Chrome（CDP 9222）→ 点验证登录
        → Air724UG 接码设备 → 花生壳 → 本机 8001 接收器
        → 提取验证码 → 填回网页 → 保存 → 重试开票
```

---

## 三、目录位置

**根目录：`<INSTALL_ROOT>\`**

```
<INSTALL_ROOT>\
│
├── LangBot\                    主程序（LangBot v4.12.1 + venv）
│   ├── 启动.bat
│   ├── data\langbot.db         配置数据库（机器人/处理器/插件/模型）
│   ├── plugins\InvoiceFileSender\    自写插件源码
│   └── startup.log
│
├── invoice-mcp\                MCP 业务层（核心）
│   ├── lemoncli_mcp.py         ★ 11 个开票工具
│   ├── relogin_bridge.py       ★ 重登桥接（subprocess 隔离）
│   ├── server.py               早期 mock 版本（已停用）
│   └── LEMONCLI-配置.md
│
├── code-receiver\              自动登录 + 接码
│   ├── receiver.py             ★ 验证码接收器（:8001）
│   ├── get_code.py             ★ 取码器
│   ├── auto_relogin.py         ★ 按需重登（Playwright）
│   ├── 启动接收器.bat
│   ├── credentials.local.json   柠檬云账号（敏感）
│   ├── chrome_profile\          Chrome 登录态
│   └── dump\                    调试产物
│
├── invoice-workspace\          开票工作区
│   ├── invoice-issue\tasks\    每个任务一个 JSON
│   ├── invoice-issue\...\      预览 HTML/PDF
│   └── invoice-files\          正式发票 PDF/OFD
│
├── 全场景开票skill\             柠檬云官方 CLI
│   └── invoice-issue\launchers\windows-amd64\skill-launcher.exe
│
├── dist\                       插件安装包
│   └── InvoiceFileSender-0.2.6.lbpkg
│
├── invoice-files\              正式发票文件（按月份）
├── wechatpad\                  废弃的个人微信方案（Docker）
└── README.md                   本文件
```

---

## 四、核心文件说明

| 文件 | 作用 |
|---|---|
| `invoice-mcp\lemoncli_mcp.py` | **11 个开票工具**，MCP Server 主体 |
| `invoice-mcp\relogin_bridge.py` | 桥接：用 subprocess 调重登，避免阻塞 MCP |
| `code-receiver\receiver.py` | 接收 Air724UG 推来的短信，正则提取验证码 |
| `code-receiver\get_code.py` | 取码器（命令行 + 供其他脚本 import） |
| `code-receiver\auto_relogin.py` | 按需重登：定位企业 → 验证登录 → 取码 → 保存 |
| `LangBot\plugins\InvoiceFileSender\` | 把 PDF/图片附到回复消息里发出 |
| `dist\InvoiceFileSender-0.2.6.lbpkg` | 当前插件包 |

### 11 个 MCP 工具

```
lemon_health              环境自检
lemon_list_sellers        查销售方候选（支持关键词过滤，5 分钟缓存）
lemon_search_buyer        搜购买方补税号
lemon_check_tax_no        税号校验（GB 32100 校验位）
lemon_quote               金额试算（强制调用，禁止心算）
lemon_draft_invoice       生成发票预览（返回文字 + 票样 PDF）
lemon_confirm_invoice     正式开票（登录失效会自动重登并重试）
lemon_task_result         查已有任务状态（纯本地读取）
lemon_auth                开票权限认证（扫码）
lemon_history             历史记录（可按票号检索）
lemon_customer_profile    客户画像（次数、金额、常开项目、税率）
```

---

## 五、端口与外部入口

| 端口 | 用途 |
|---|---|
| **5300** | LangBot Web UI + API |
| **8001** | 验证码接收器（花生壳映射入口） |
| **9222** | Chrome 调试端口（CDP，自动重登用） |
| 1239 | WeChatPad 个人微信（已废弃） |

**外网入口：** `http://<FRP_HOST>/webhook/sms`
（花生壳映射到本机 8001，接码设备往这里 POST 短信）

---

## 六、启动与运行

### 1. LangBot

```powershell
cd '<INSTALL_ROOT>\LangBot'
$env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'
$env:LITELLM_LOCAL_MODEL_COST_MAP='True'   # 跳过 GitHub 拉取，启动快 40 秒
& '.venv\Scripts\python.exe' main.py
```

### 2. 验证码接收器

双击 `code-receiver\启动接收器.bat`，或：

```powershell
cd '<INSTALL_ROOT>\code-receiver'
& '<INSTALL_ROOT>\LangBot\.venv\Scripts\python.exe' receiver.py
```

### 3. Chrome（自动重登用）

**不需要手动开** —— `auto_relogin.py` 发现 9222 没监听会自动用 DETACHED 方式拉起，
即使脚本崩溃或被 kill，浏览器也不会被带走。

---

## 七、关键技术决策（踩过的坑）

| 问题 | 处理 |
|---|---|
| 企业微信智能机器人**不能主动推送**（send_message 一律 500） | 只能被动回复，所以关掉流式输出（`enable-stream-reply=false`），让媒体组件走非流式路径 |
| 流式输出时媒体组件只在「最后一帧」发，且有 bug | 关流式是唯一稳定解法 |
| LangBot 只发 `resp_message_chain[-1]`，新增链会被丢 | 用 EventListener 覆写 `reply_message_chain` |
| 一次请求触发两次 `finish_reason='stop'`（工具提示 + 最终回复） | 用 `funcs_called` 是否为空区分为最终回复 |
| LangBot 的 `message_chain_data` 声明 dict 但解析要 list | 改走 HTTP 接口 `POST /api/v1/platform/bots/{uuid}/send_message` |
| 预览 HTML 固定 1050px 宽，A4 纸放不下 | 注入 `@page A4 + html{zoom:0.68}` 缩放 |
| 柠檬云 API 限流（42902） | 3 秒节流 + 5 分钟缓存 |
| 5 分钟防重复锁 | 失败复用原 task_file 重试，不新建任务 |
| 税局登录失效需要人工收验证码 | 接码设备 + 花生壳 + Playwright 全自动 |
| Chrome 会话 cookie 是会话级，浏览器一关就丢 | 用命令行独立启动 Chrome + CDP 连接，浏览器常驻 |

---

## 八、依赖环境

```
操作系统：Windows（PowerShell）
Python：3.12（LangBot 的 venv）
浏览器：Chrome（自动重登）
硬件：Air724UG 短信转发模块 + 手机卡
网络：花生壳内网穿透（<FRP_HOST>）
```

**Python 包：**
```
playwright（自动重登）
pymupdf（调试时渲染 PDF，非必需）
requests
```

**安装镜像：** `-i https://pypi.tuna.tsinghua.edu.cn/simple`（直连 PyPI 会超时）

---

## 九、配置文件位置

| 配置 | 位置 |
|---|---|
| MCP 配置（LangBot 界面上填） | LangBot 管理页 → 扩展 → lemoncli |
| 环境变量（7 个 LEMON_*） | 同上，MCP 配置里 |
| 柠檬云账号密码 | `code-receiver\credentials.local.json` |
| Chrome 登录态 | `code-receiver\chrome_profile\` |
| 企微机器人 BotId/Secret | LangBot 数据库 `bots` 表 `adapter_config` |
| 柠檬云 API Key | MCP 环境变量 `LEMON_API_KEY` |

---

## 十、⚠️ 分享前必须删除的敏感文件

**这个目录包含真实密钥和账号，分享前请清理：**

```
code-receiver\credentials.local.json     柠檬云账号密码（明文）
code-receiver\chrome_profile\            Chrome 登录态（含会话 cookie）
LangBot\data\langbot.db                  含企微机器人 Secret、模型 API Key
invoice-mcp\invoice.db / selftest.db     测试数据
code-receiver\dump\                      截图可能含企业信息
invoice-workspace\invoice-issue\tasks\   含真实发票数据
invoice-files\                           含真实发票 PDF
```

**另外这些是个人/业务数据，也建议脱敏：**

```
- 企业名称、统一社会信用代码
- 手机号（税局实名账号）
- 代理机构税号
```

**如果只是看代码结构，可以只保留这些：**

```
invoice-mcp\lemoncli_mcp.py
invoice-mcp\relogin_bridge.py
code-receiver\receiver.py
code-receiver\get_code.py
code-receiver\auto_relogin.py
LangBot\plugins\InvoiceFileSender\  （源码，不含 lbpkg）
```

---

## 十一、现状

**已跑通：**

```
✅ 真票开具（柠檬云 → 电子税局）
✅ 票样预览（文字 + PDF）
✅ 正式发票 PDF/OFD 落地
✅ 文件自动发送（企业微信被动回复）
✅ 销售方选择（多企业）
✅ 税号校验、金额试算
✅ 客户历史 / 画像
✅ 失败任务复用重试
✅ 限流保护、频率缓存
✅ 按需自动重登（接码设备 + Playwright）
```

**待办：**

```
⬜ 新企业首次配置（需人工填税局账号密码）
⬜ 红冲流程
⬜ 客户身份绑定（微信用户 ↔ 企业税号）
⬜ 批量开票
⬜ 月度统计报表
```

---

*生成时间：2026-12-12*
