# M0 开工前探针工具包（企业微信智能机器人长连接）

四个探针，全部用 **官方 Python SDK `wecom-aibot-python-sdk`**（PyPI，WecomTeam 官方组织）建长连接，
纯 Python、无框架、单文件可跑。目的只有一个：在正式开工前，把三件只能真机验的事（四元组字段、
被动回复窗口、单聊）和一件移植风险（uploadMedia 三步）用实测数据钉死。

```
m0-probe/
├─ p1_fields_probe.py      P1 长连接四元组探针
├─ p2_reply_window.py      P2 被动回复窗口计时
├─ p3_single_chat.py       P3 单聊可用性
├─ p4_upload_media.py      P4 uploadMedia 三步移植验证
├─ requirements.txt
├─ config.example.json     复制成 config.local.json 再填凭据
├─ .gitignore              默认忽略 config.local.json 与 results/
├─ README.md               本文件（runbook）
├─ 结果记录表.md           四张空表，跑完往里填
└─ results/                运行后自动生成（原始帧 JSON / CSV / 汇总 JSON）
```

---

## 0. 必须先看：只在测试机器人上跑

**长连接是「同一个机器人单实例」通道：新连接会把旧连接踢下线。**
所以：

- 只拿 **测试机器人** 的 `bot_id` / `secret` 来跑；
- 不要把生产机器人（群里正在用的那个）的凭据填进来，否则跑探针期间生产机器人会掉线；
- 同一个测试机器人同一时间只跑一个探针脚本（P1/P2/P3/P4 不要同时开）。

如果 SDK 装不上或缺文档，见第 8 节「装不上怎么办」，不要假装跑通。

---

## 1. 环境准备（Windows 专用机）

```bat
cd /d E:\其他软件\自动开票\m0-probe
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -c "import aibot; print(aibot.__version__ if hasattr(aibot,'__version__') else 'ok')"
```

要求：

- Python 3.10+（SDK 声明 3.8+，实测 3.13 可装可导入）；
- 能出网访问 `wss://openws.work.weixin.qq.com`（公司网络若拦 WSS，先找网管放行）；
- 不需要开任何本地端口，不需要 Chrome，不需要 8001。

每个脚本都可以先看参数：

```bat
python p1_fields_probe.py --help
python p2_reply_window.py --help
python p3_single_chat.py --help
python p4_upload_media.py --help
```

---

## 2. 凭据放哪

两种方式，二选一，**优先环境变量**（不落盘）：

方式 A：环境变量（当前命令行窗口有效）

```bat
set WECOM_BOT_ID=测试机器人的bot_id
set WECOM_BOT_SECRET=测试机器人的secret
```

方式 B：本地配置文件

```bat
copy config.example.json config.local.json
notepad config.local.json
```

```json
{
  "bot_id": "测试机器人的bot_id",
  "secret": "测试机器人的secret",
  "test_userid": "P3 主动发起用的测试成员 userid（可选）",
  "test_chatid": "测试群 chatid（可选，P4 --send-to 用）"
}
```

- `config.local.json` 已被 `.gitignore` 忽略，**不要提交、不要发群、不要贴工单**；
- 脚本不会把 `secret` 写进任何日志和 JSON；SDK 日志也经过脱敏；
- 缺凭据时脚本会直接告诉你缺什么并退出（退出码 2），不会静默跑。

---

## 3. 防泄漏规则

| 规则 | 说明 |
| --- | --- |
| 凭据只在环境变量 / `config.local.json` | 代码里没有任何密钥，`config.local.json` 默认 gitignore |
| 日志不打 secret | 4 个脚本都内置脱敏：`secret` / `token` / `aeskey` 等字段值替换为 `***REDACTED***`，且会把 secret 原文从任意字符串里剔除 |
| `results/` 视为敏感目录 | 里面会有 `chatid`、`from.userid`、`msgid`、`media_id`、文件 `aeskey`（已打码）——够定位问题，但不要外发 |
| 用完就清 | 探针跑完、结论抄进记录表后，`results/` 可打包归档到受控目录或删除 |
| 测试数据 | P4 默认自动生成一个写着「NOT AN INVOICE」的占位 PDF，不含任何真实发票数据 |
| 凭据轮换 | 探针期间如果怀疑泄漏，直接在企微后台重置机器人 secret（这也是清单 E13 的要求） |

---

## 4. 四个探针怎么跑

> 每个探针跑之前都先确认：**用的是测试机器人**，且没有别的进程连着同一个机器人。

### P1 `p1_fields_probe.py` —— 长连接四元组

**要回答**：`chatid` / `chattype` / `from.userid` / `msgid` 有没有、长什么样；`userid` 是明文还是密文；
`msgid` 是否稳定（重复投递？重试换新？）；连接事件与重连次数。

```bat
python p1_fields_probe.py --duration 900
```

**人要做什么**：看到「认证成功」后，用测试成员在企微里发 3~5 条消息，**群聊发几条、单聊也发几条**。

**输出**：

- 控制台：每条消息打印四元组与 `body` 字段列表；
- `results/p1_raw_frames_<时间>.json`：SDK 原始帧完整结构（字段名齐全，敏感值已打码）；
- `results/p1_summary_<时间>.json`：四元组明细 + 结论行。

**怎么判**：`chatid` 是否为空、`chattype` 是否 `group/single`、`userid` 形态是「明文」还是「密文(疑似)」
（脚本按形态粗判，最终以企微后台能看到的 userid 对照为准，填表时写人工结论）。

---

### P2 `p2_reply_window.py` —— 被动回复窗口

**要回答**：收到消息后最晚隔多久还能回；失败临界点在哪；回复里带文件能不能成功。

**为什么一档要发一条消息**：被动回复的时限绑在「那一条消息的 req_id」上，同一条消息只能测一个延迟。

```bat
:: 先小范围摸底（可选）
python p2_reply_window.py --delays 1,2,5,10

:: 完整阶梯：1,2,5,10,20,30,45,60,90,120,180,240,300 秒
python p2_reply_window.py
```

**人要做什么**：脚本提示「等待第 N 条触发消息」时发一条；看到「▶ 可以发下一条了」再发下一条。
一共 13 档，就是 13 条消息。测完回企微里确认这些回复是否真的出现在会话里（记录表有「客户端是否可见」列）。

**退避已内置**：相邻两次发送至少间隔 1.2 秒（绝不同一秒连发）；每档冷却 5 秒；失败后冷却翻倍（5→10→20→40→60 封顶）。

**输出**：`results/p2_delay_results_<时间>.csv`（utf-8-sig，Excel 直接开）+ `p2_delay_summary_<时间>.json`，
控制台最后打印「延迟秒数 → 成功/失败 → errcode」整张表和「最大成功延迟 / 最小失败延迟」。

**文件模式**（单独测「回复里带文件」）：

```bat
:: 1) 先上传拿到 media_id
python p4_upload_media.py --pdf D:\test\small.pdf
:: 2) 用 media_id 测带文件的被动回复
python p2_reply_window.py --mode file --media-id 上面输出的media_id
```

文件模式只测一档（默认延迟 5 秒，可用 `--file-delay` 改），结果写 `results/p2_file_results_<时间>.csv`。

---

### P3 `p3_single_chat.py` —— 单聊可用性

**要回答**：能不能收到单聊消息、能不能在单聊里回复、能不能主动发起单聊。**不支持就写不支持，未观测到就写未观测到。**

```bat
:: A 组：成员主动发起（默认）
python p3_single_chat.py

:: B 组：尝试主动发起
python p3_single_chat.py --mode active --userid 测试成员userid --duration 120

:: A + B 一起
python p3_single_chat.py --mode both --userid 测试成员userid
```

**人要做什么**：A 组时在企微里点开机器人会话直接发单聊消息（不要发群里）；B 组时去会话里看有没有收到
脚本主动推的那条。

**输出**：`results/p3_single_chat_<时间>.json`，控制台打印三行结论 + 综合结论。

**判定口径**：接口 `errcode=0` 只记「接口成功」；成员客户端是否可见必须人工确认。
没收到任何单聊消息时，结论是「未观测到 → 本探针无法判定」，**不要写成「不支持」**。

---

### P4 `p4_upload_media.py` —— uploadMedia 三步

**要回答**：Node 版 `uploadMedia()` 的三步请求格式是什么；Python 能不能等价实现；
上传一个小 PDF 拿 `media_id` 再发文件，能不能成功。

```bat
:: 只看协议说明
python p4_upload_media.py --show-spec

:: 只上传（默认自动生成 results/sample_test.pdf）
python p4_upload_media.py

:: 上传 + 被动回复文件（等待你在群里发一条消息作为触发）
python p4_upload_media.py --pdf D:\test\small.pdf --reply

:: 上传 + 主动发送到群
python p4_upload_media.py --pdf D:\test\small.pdf --send-to 测试群chatid

:: 实测分片序号是 0 基还是 1 基
python p4_upload_media.py --chunk-index-base 1 --reply
```

**输出**：`results/p4_upload_<时间>.json`，逐步记录 init / chunk / finish 的请求字段、响应、errcode、
以及最终 `media_id`（`base64_data` 只记长度不记内容，避免文件膨胀）。

---

## 5. 跑完填哪几行 → 哪张表

| 探针 / 结果 | 填到《结果记录表.md》的 |
| --- | --- |
| P1 每条消息的四元组 | **P1 表**（一行一条消息） |
| P1 的 connected / authenticated / disconnected / reconnecting | **P1 连接事件表** |
| P1 控制台最后 5 行结论（chatid 情况、userid 形态、msgid 稳定性） | **P1 表**下方「P1 结论」 |
| P2 延迟阶梯每一档 | **P2 延迟表**（一行一档） |
| P2 文件模式结果 | **P2 文件表** |
| P2 的「最大成功延迟 / 最小失败延迟」 | **P2 结论** |
| P3 控制台三行 | **P3 表**（A/B 两行）+ **P3 结论** |
| P4 三步请求/响应/errcode + 发文件结果 | **P4 表**（init / chunk / finish / 发文件 各一行） |
| P4 的 U1~U6 未确认项 | **P4 未确认项表** |
| 以上全部 | **结论汇总表**（一行一个探针，写「阻塞 / 不阻塞开工」） |

对应到《开工前准备清单》：

| 清单编号 | 用哪个脚本 | 证据文件 |
| --- | --- | --- |
| A-1 四元组 | `p1_fields_probe.py` | `results/p1_raw_frames_*.json`、`p1_summary_*.json` |
| A-2 回复窗口 / 带文件 | `p2_reply_window.py`（带文件需先跑 `p4_upload_media.py`） | `results/p2_delay_results_*.csv`、`p2_file_results_*.csv` |
| A-3 单聊 | `p3_single_chat.py` | `results/p3_single_chat_*.json` |

---

## 6. P4 的 Node 三步协议（现状与未确认项）

来源：`@wecom/aibot-node-sdk` 1.0.7 的 `uploadMedia()` 源码与 `types/api.d.ts`。
**官方 Python SDK 1.0.2 没有 `upload_media`，也没有 `replyMedia`；这三步全部走 WebSocket 帧，不是 REST。**

| 步骤 | cmd | body 字段 | 返回 |
| --- | --- | --- | --- |
| 1 初始化 | `aibot_upload_media_init` | `type`, `filename`, `total_size`, `total_chunks`, `md5` | `body.upload_id` |
| 2 分片 | `aibot_upload_media_chunk` | `upload_id`, `chunk_index`, `base64_data` | `errcode=0` |
| 3 完成 | `aibot_upload_media_finish` | `upload_id` | `body.media_id`、`body.type`、`body.created_at` |

- 分片大小：**512KB（Base64 编码前）**；最多 **100 片**（约 50MB）；Node 版对分片数/大小做的是**本地校验**；
- 顺序：init → chunk（可并发，本脚本串行）→ finish；`media_id` 拿到后用于
  `aibot_respond_msg`（被动回复）或 `aibot_send_msg`（主动发送）的 `file.media_id`。

**未确认项（脚本里都标了 TODO，不要当结论写进方案）**：

| 编号 | 未确认的事 | 现在的处理 | 怎么验证 |
| --- | --- | --- | --- |
| U1 | `chunk_index` 从 0 还是 1 开始（类型注释写 1 基，Node 实现用 0 基） | 默认 0（跟 Node 实现一致） | 用 `--chunk-index-base 1` 再跑一次，看是否报错/文件是否损坏 |
| U2 | `md5` 是否必填 | 默认传 | 手工去掉 `md5` 再跑一次（改一行），看 init 是否报错 |
| U3 | 100 片 / ~50MB 是否为服务端硬限制 | 按 Node 的本地校验值 | 传一个 >50MB 文件，看是本地拦截还是服务端报错 |
| U4 | `media_id` 有效期是否 3 天 | 按官方注释写「3 天」 | 上传后隔天再发，看是否仍可用 |
| U5 | 单分片 512KB 是否服务端上限 | 按 Node 常量 | 改大分片再传，看服务端是否拒绝 |
| U6 | 是否存在 REST 上传接口 | 未发现（Node 走 WS） | 抓包 Node 版上传，确认有没有 HTTPS 请求；`--http-draft` 有说明 |

---

## 7. 常见错误码 / 现象对照

> 错误码以企业微信官方文档为准；下表是排查顺序，不是权威定义。

| 错误码 / 现象 | 大概率原因 | 先查什么 |
| --- | --- | --- |
| `errcode=0` | 成功（只是服务端收下） | 客户端是否真的看到，要人眼确认 |
| `853000` | `invalid bot_id or secret`（本工具包实测抓到的认证失败码） | 凭据是否复制错/带了空格、机器人是否被停用；回企微后台重新复制 |
| `40001` | secret 不对 / 凭据串了机器人 | `config.local.json` 是不是生产机器人的；后台重置 secret 后重填 |
| `40013` | bot_id（corpid）不合法 | 机器人是否被删除/停用；复制时是否带了空格 |
| `42001` | token 过期 | 本探针链路用 bot 凭据不直接用 token，遇到就重启脚本重连 |
| `45009` | 接口频率超限 | 是不是同一秒连发了多条；P2 的冷却是否被跳过 |
| `48001` | 接口未授权 | 机器人能力/可见范围没开；找超管看后台权限 |
| `60020` | 访问 IP 不在白名单 | 专用机出口 IP 变了；后台可信 IP 需要更新 |
| `40003` / `60111` | userid 不合法 / 不存在 | P3 的 `--userid` 是否写错；是密文还是明文 |
| `86003`（若出现） | 素材/文件相关限制 | 文件类型、大小是否超限 |
| `Reply ack timeout (5.0s)` | 发出去 5 秒没收到服务端回执 | 网络抖动，或连接已被踢；看是否同时开了两个进程 |
| `WebSocket not connected` | 连接已断 | 心跳/网络；看 disconnected 原因 |
| 认证失败 `Authentication failed` | bot_id/secret 不对 | 同上 40001 |
| 刚连上就被断开 | **同一个机器人有另一个连接**（最常见） | 关掉别的 LangBot / 旧脚本，再重试 |
| P1 收不到任何消息 | 消息发到了别的机器人 / 机器人不在该群 / 可见范围不含该成员 | 群成员列表、机器人可见范围 |

---

## 8. 装不上怎么办（SDK 或文档缺失）

按顺序试，**不要假装跑通**：

1. 换源重装：
   ```bat
   pip install -i https://pypi.tuna.tsinghua.edu.cn/simple wecom-aibot-python-sdk
   ```
2. 指定版本：`pip install wecom-aibot-python-sdk==1.0.2`（仓库当前最新为 1.0.2）。
3. 离线 wheel：在有网机器 `pip download wecom-aibot-python-sdk -d wheels`，拷到专用机
   `pip install --no-index --find-links=wheels wecom-aibot-python-sdk`。
4. 仍装不上：改用 Node 版 `@wecom/aibot-node-sdk@1.0.7` 跑同样四个探针（P4 的三步格式就是从它源码读出来的），
   结论记进同一张表，并在表里注明「用 Node 版跑的」。
5. 文档缺失时：以 `python -c "import aibot, inspect; print(inspect.getsource(aibot.client))"` 的源码为准，
   不要按博客猜字段名。

> 本工具包编写时已核对真实源码：`aibot` 1.0.2 的 `WSClient` 暴露
> `connect / disconnect / reply / reply_stream / reply_welcome / reply_template_card /
> reply_stream_with_card / update_template_card / send_message / download_file / run`，
> 事件为 `connected / authenticated / disconnected / reconnecting / error / message* / event*`；
> **没有** `upload_media` / `reply_media` / `send_media_message`。P4 因此用 SDK 的
> `client._ws_manager.send_reply(req_id, body, cmd)`（私有方法）复刻 Node 的三步。

---

## 9. 已知局限

- `chatid` 按官方类型定义「仅群聊返回」，单聊是否有 `chatid` 以 P1 实测为准；
- `userid` 明文/密文由脚本按形态粗判，最终结论要人工对照企微后台；
- P2 的「成功」= 服务端回执 `errcode=0`，是否真的展示给用户仍需人眼确认（记录表有该列）；
- P2 每档都需要人发一条触发消息，不能全自动；13 档大约需要 20~30 分钟（含冷却）；
- P4 的 `media_id` 只验证到「能发出去」，有效期/上限等 U1~U6 仍待补测；
- 探针只测「通道能力」，不测业务开票链路（柠檬云、税局、PDF 生成不在本工具包范围）。
