# 契约层：5 份接口契约 + 校验器（v3.0 §3）

本目录把《路线图-AI自动开票系统v3.0》第 3 章的「四份接口契约 + 一份点选凭证」落成机器可校验的 JSON Schema（Draft 2020-12），并提供一个按 `schema_version` 分派、报错带 JSON Pointer 与中文说明的 Python 校验器。

- 只实现文档写了的字段；未新增字段、未放宽枚举、未删必填项。
- 文档没写清的地方不猜，统一记入文末「含糊 / 前后不一致清单」。
- 不包含业务逻辑（状态机执行、库触发器、脱敏实现、HTTP/MCP 服务等），只做契约校验。

## 1. 文件清单

| 文件 | 契约 | 文档章节 |
|---|---|---|
| `session_event.v1.schema.json` | `SessionEvent v1`（`session_event/1`） | §3.1 |
| `invoice_task.v1.schema.json` | `InvoiceTask v1`（`invoice_task/1`） | §3.2 / §3.2.1 |
| `auth_state.v1.schema.json` | `AuthState v1`（`auth_state/1`） | §3.3 |
| `config.v1.schema.json` | `Config v1`（`config/1`） | §3.4 |
| `org_select_ticket.v1.schema.json` | `OrgSelectTicket v1`（`org_select_ticket/1`） | §3.7 |
| `validator.py` | 校验器 + 契约级规则 + 锁键口径 + 模型输出净化 | §3.0 / §3.5 / §3.2.1 / §3.7 |
| `../tests/test_*.py` | 每份契约的正例 / 反例（pytest） | — |

通用约定（§3.0）体现在五份 schema 里：`snake_case`、ISO-8601 带时区、金额用**分**（整数）、`schema_version` 必带、未知字段默认忽略（`additionalProperties` 不置 `false`），以及「契约内不出现明文凭据 / cookie / 验证码」。

> schema 的 `$id` 使用 `https://schemas.invoice-system.local/v1/...` 作为稳定标识，不对外解析、不依赖网络。

## 2. 安装与运行

```bash
pip install jsonschema pytest
python -m pytest -q tests          # 当前基线：117 passed
python -m contracts.validator path/to/doc.json
python -m contracts.validator a.json b.json --org-catalog catalog.json
```

`--org-catalog` 是可选的主体清单文件，格式 `{"tenant_id": ["org_id", ...]}`；提供时会校验跨机构主体（`INV-2004`）。

## 3. 校验入口

```python
from contracts.validator import (
    ContractValidationError,
    validate,                    # 按 schema_version 分派，失败抛异常
    collect_issues,              # 同上，但不抛异常，返回 Issue 列表
    validate_schema_only,        # 只跑 JSON Schema，不跑语义规则
    validate_task_transition,    # 单次状态迁移（UNKNOWN → 终态需 reconcile）
    validate_task_update,        # org_id 不可变 + 终态列级可写性
    validate_ticket_redeem,      # 点选凭证兑换（INV-2003 / INV-2004）
    validate_ticket_set,         # 同一 task_ref 只允许一张 issued
    compute_lock_key,            # 锁键口径（不含 user_id / chat_id）
    sanitize_model_output,       # 丢弃模型输出 org_id，记 INV-2005
)

validate(payload)                         # 结构 + 语义
validate(payload, org_catalog={"tenant_demo": ["org_demo_01"]})
validate(updated_task, previous=old_task) # 追加不可变性校验
validate(ticket, sibling_tickets=[other]) # 追加出票唯一性校验
```

`ContractValidationError.issues` 是 `Issue` 列表，每条包含：

```json
{
  "rule": "WAIT_AUTH_AFTER_SUBMIT",
  "pointer": "/remote_task_file",
  "message": "WAIT_AUTH 只能在提交动作发起之前进入：remote_task_file 必须为空（已产生则只能进 UNKNOWN）",
  "doc_ref": "§3.2.1"
}
```

文档已定义错误码的规则会额外带 `error_code`，如 `INV-2003` / `INV-2004` / `INV-2005`。
中文说明与 JSON Pointer 均直接可读；指针按 RFC 6901 转义（`~0` / `~1`）。

## 4. 规则速查

### 4.1 SessionEvent（§3.1）

| rule | 含义 |
|---|---|
| `SESSION_MSG_TYPE_REJECTED` | 一期只接受 `text`，`image` / `file` / `event` / `unsupported` 一律拒收 |
| `SESSION_ATTACHMENTS_NOT_EMPTY` | `attachments` 恒为空数组（schema 侧 `maxItems: 0`） |
| `FORBIDDEN_SECRET_FIELD` | 契约内出现 `cookie` / `code` / `sms_code` / `verify_code` / `password` / `secret` / `api_key` 等字段名 |

`chat_type` 只允许 `group` / `single`（schema `enum` 强制）。S8 起单聊放开：单聊
`chat_id` 恒为空字符串，会话键取 `user_id`；群聊缺少 `chat_id` 仍由网关以
`SESSION_GROUP_CHAT_ID_MISSING` 拒收。

### 4.2 InvoiceTask（§3.2 / §3.2.1）

| rule | 含义 |
|---|---|
| `TERMINAL_TRANSITION` | 终态之间不可互转（`SUCCEEDED` / `FAILED_FINAL` / `CANCELLED` / `EXPIRED`） |
| `UNKNOWN_MANUAL_ONLY` | `UNKNOWN` 禁止自动重试（回 `SUBMITTING` / `FAILED_RETRYABLE`）、禁止自动关闭，只能人工对账 |
| `UNKNOWN_RECONCILE_REQUIRED` | `UNKNOWN → SUCCEEDED / FAILED_FINAL` 必须写 `reconcile{by, at, evidence}` |
| `INVALID_TRANSITION` | 迁移不在 §3.2.1 迁移表内（如 `SUBMITTING → WAIT_AUTH`） |
| `ORG_IMMUTABLE` | `org_id` / `org_bound_at` / `org_source` 写入后不可改，换主体只能整单作废重开 |
| `ORG_REQUIRED` | 需要主体的状态（从 `PARSED` 起）`org_id` 不得为空 |
| `LOCK_KEY_WITHOUT_ORG` | 主体未定算不出 `lock_key`，`NEED_ORG` 不得写锁键 |
| `NEED_ORG_PENDING_WINDOW` | `NEED_ORG` 必须带 `org_pending.expire_at` |
| `WAIT_AUTH_AFTER_SUBMIT` | `WAIT_AUTH` 只在提交前进入，`remote_task_file` 必须为空 |
| `WAIT_AUTH_DEADLINE` | `WAIT_AUTH` 必须带 `suspend.resume_deadline`，不得永久挂起 |
| `QUOTE_REQUIRED` | 越过 `QUOTED` 后 `quote_id` 必填（未试算不得草稿） |
| `AMOUNT_MUST_BE_CENT` | 金额必须是「分」的整数，`100000.0` 这类浮点元被拒 |
| `TERMINAL_FIELD_LOCKED` | 终态后只能写 §2.2 验收 10 的封闭列 |
| `TERMINAL_AT_REQUIRED` / `TERMINAL_AT_NOT_ALLOWED` | 终态必须有 `terminal_at`，非终态必须为 `null` |
| `STATE_HISTORY_LAST_MISMATCH` | `state_history` 末条必须等于当前 `state` |
| `CROSS_TENANT_ORG`（`INV-2004`） | 主体不在本机构清单，不做就近匹配 |
| `MODEL_ORG_ID_DROPPED`（`INV-2005`） | 由 `sanitize_model_output()` 产出：模型输出里的 `org_id` 一律丢弃并留痕 |

### 4.3 AuthState（§3.3）

| rule | 含义 |
|---|---|
| `AUTH_PROBE_RESULT_FREETEXT` | 探针结论优先五个白名单枚举；出现自由文本必须带 `last_probe_result_sha256` |
| schema `additionalProperties: false` | 确认弹窗只允许 `masked_hint` / `org_name` / `requester_name` / `requested_at` 四个要素 |
| `FORBIDDEN_SECRET_FIELD` | 任何层级出现 `code` / `sms_code` / `verify_code` 一律拒收；`ticket.code_present` 是唯一与码相关的字段 |
| `cdp_port` 为 `const 9222` | Chrome 必须独立启动 + CDP 常驻 |

### 4.4 Config（§3.4）

| rule | 含义 |
|---|---|
| `CONFIG_ALERT_THRESHOLD_MISMATCH` | `ops.alert.disk_warn_pct` / `disk_block_pct` 必须与 `storage.capacity` 同值 |
| `const` 约束 | `storage.mode=K1`、`local_runtime.mode=read_write`、`local_archive.layout=by_year`、`immutable_append=true`、`invoice.require_quote=true`、`access_log` 三项全 `false`、`config_signature.required=true` + `algo=hmac-sha256`、`ops.alert.channel=wecom_robot`、`cdp_port=9222` |
| `FORBIDDEN_SECRET_FIELD` | 明文 `secret` / `api_key` / `password` 等一律拒收；密钥只能 `*_ref` |

### 4.5 OrgSelectTicket（§3.7）

| rule | 含义 |
|---|---|
| `TICKET_TTL` | TTL 必须 0 < Δ ≤ 300 秒 |
| `TICKET_DIGEST_MISMATCH` | 卡片摘要的 `task_ref_tail6` 必须等于 `task_ref` 末 6 位 |
| `TICKET_REDEEMED_FIELDS` / `TICKET_ISSUED_DIRTY` | `redeemed` 必须有兑换时间与兑换人；`issued` 不得带兑换字段 |
| `TICKET_PROXY_MODE_REQUIRED` / `TICKET_PROXY_REASON_REQUIRED` / `TICKET_SELF_MODE_CONFLICT` | 代点必须留痕；`redeemed_by ≠ user_id` 时不得标 `self` |
| `TICKET_NOT_ISSUED` / `TICKET_EXPIRED` / `TICKET_USER_MISMATCH` / `TICKET_ORG_MISMATCH` / `TASK_ORG_ALREADY_BOUND`（`INV-2003`） | 兑换失败条件；任务主体已绑定后兑换还不得新增锁键 |
| `TICKET_TENANT_MISMATCH`（`INV-2004`） | 跨机构兑换 |
| `TICKET_SINGLE_ISSUED` / `TICKET_REISSUE_AFTER_REDEEM` | 同一 `task_ref` 只允许一张 `issued`；已 `redeemed` 后不再出票 |

## 5. 实现口径（文档未新增字段，仅为可执行性做的取舍）

1. **子对象必填性**：文档只给顶层字段标了必填，子对象内部多数没标。本实现采取「出现即校验、缺失不判错」，例外是文档另有强制的：`reply` 三要素、`task_digest` 三要素、`reconcile{by,at,evidence}`、`state_history` 的 `state`/`at`（且至少 1 条）、`confirm_dialog` 四要素。
2. **Config 必填**：§3.4 表没有必填列，本契约要求 `schema_version` + `tenant_id` + 八个一级分组（`agency` / `wecom` / `model` / `invoice` / `storage` / `auth` / `ops` / `security`）存在；组内除写死值外不强制。
3. **`const` 取舍**：只把文档写明「必须 / 固定 / 只增不改」的值设为 `const`；花括号里像示例值的（如 `freeze_after_days:14`、`retention_full_weeks:8`）按类型校验，不锁死。
4. **`org_id` / `terminal_at`**：为兼顾「字段必填」与「NEED_ORG 未定主体」「非终态无终态时间」，类型取 `string|null`，必填保留，用状态规则约束何时必须非空。
5. **`invoice_type`**：按文档字面使用中文枚举 `数电普票` / `数电专票`。
6. **锁键拼接**：`corpid|org_id|指纹`、指纹内 `税号|金额(分)|票种|items_digest`、行间 `\n`，分隔符文档未定义，仅作本实现口径。
7. **错误码**：文档明确给出的码（`INV-2003` / `INV-2004` / `INV-2005`）随 `Issue.error_code` 返回；其余契约级违规用稳定 `rule` 标识，不虚构错误码。

## 6. 含糊 / 前后不一致清单（30 条）

> 处理原则：能按字面实现的按字面实现；不能的只记录、不发明字段或枚举。下表「本契约处理」列即当前实现口径。

1. **§3.0 必带三件套与各契约字段表不一致**：`schema_version` / `trace_id` / `idempotency_key` 三件套只有 `SessionEvent` 齐；`InvoiceTask`、`AuthState` 无 `idempotency_key`；`Config`、`OrgSelectTicket` 连 `trace_id` 也没有。
   本契约：按各节字段表实现，未补字段。
2. **§3.0 「未知字段必须忽略」与「契约里不出现明文凭据 / cookie / 验证码」冲突**：严格忽略未知字段就无法拦截 `cookie`、`sms_code`。
   本契约：未知字段默认忽略，但对敏感字段名显式拒收（`*_ref` 不被误伤）。
3. **§3.1 非 `text` 拒收没有对应错误码**：`GW-` 系列只有 `GW-001~004`，无「消息类型不支持」。
   本契约：规则 `SESSION_MSG_TYPE_REJECTED` 拒收，`error_code` 留空。
4. **§3.1 `attachments` 「一期恒为空数组」与「保留字段仅为向前兼容」**：既要求恒空又要保留字段。
   本契约：`maxItems: 0` 强制为空。
5. **§3.2 `terminal_at` 标为必填，但非终态任务没有终态时间**。
   本契约：必填 + `string|null`，非终态要求 `null`。
6. **§3.2 `org_id` 标为必填，但 `NEED_ORG` 的定义就是主体未定**。
   本契约：必填 + `string|null`，用状态规则要求 `PARSED` 起必须非空。
7. **§3.2 `invoice_type` 只写「数电普票 / 数电专票」中文枚举，未给代码值**。
   本契约：按中文字面值实现；ASCII 编码待定。
8. **§3.2 `items[]` 子字段类型不全**：`policy_flag` 无类型，`qty` / `tax_rate` 无类型与精度，`unit_price` 只在锁键规则里写明「分」。
   本契约：`qty` / `tax_rate` 用 `number`，`policy_flag` 允许 `string|boolean`，金额字段强制整数分。
9. **§3.2 子对象必填性缺失**：`state_history` / `suspend` / `reconcile` / `tool_calls` 元素均未标必填。
   本契约：`state_history` 要求 `state` / `at`，其余「出现即校验」，另有规则在需要时强制。
10. **§3.2 `quote_result` 结构未定义；`tax_bureau_code` 声称「枚举化」但未列值；`reconcile.conclusion` 无枚举**。
    本契约：`quote_result` 仅要求 `object`，后两者按 `string`。
11. **§3.2 `attempt` / `max_attempt` / `suspend.attempts` 三者关系未定义**（是否共用计数、挂起次数是否计入重试）。
    本契约：只校验整数，不做交叉约束。
12. **§3.2 金额合计等式未写死**：`items` 求和是否必须等于 `amount_total` / `tax_total`，`amount_total + tax_total` 是否必须等于 `amount_with_tax`，均未说明。
    本契约：只校验「分」的整数，不做算术等式。
13. **§3.2.1 要求 `NEED_CLARIFY` 也「必须带 `expire_at`」，但 §3.2 没有澄清窗口字段**：`org_pending` 属于 `NEED_ORG`，`suspend` 属于 `WAIT_AUTH` / `MANUAL`。
    本契约：无法字段级校验，仅在此记录；需要补字段或明确复用哪个窗口。
14. **§3.2.1 锁键拼接与指纹分隔符未定义**：`sha256(corpid + org_id + 指令指纹)` 的 `+` 是字符串直拼还是带分隔符、`items_digest` 行内 / 行间用什么符号，均未写死。
    本契约：实现用 `|` 与 `\n`（见 `compute_lock_key`），属实现口径而非契约字段。
15. **§3.2.1 「三种措辞算出同一 `lock_key`」跨层**：`1000 元` / `一千元` / `1000` 的归一属解析层，契约层只接收归一后的 `amount_cent` 与税号。
    本契约：`compute_lock_key` 只证明「不含 user_id / chat_id」与「税号归一后稳定」，不覆盖中文数字转写。
16. **§3.2 时间窗口无配置项**：锁窗口 5 分钟、`NEED_ORG` 默认 30 分钟、ticket TTL 5 分钟在 §3.4 `Config` 中都没有对应字段。
    本契约：只作为规则常量，不新增配置字段。
17. **§3.3 `last_probe_result` 既规定「白名单枚举」又允许「自由文本 + sha256」**。
    本契约：五个枚举优先；非枚举值必须同时带 `last_probe_result_sha256`。
18. **§3.3 `ticket` 整体是「待法务确认的暂定条款」，却已计入 M0 必签契约**。
    本契约：按现文实现，`description` 标注暂定，A-10 落地后补签。
19. **§3.4 `Config` 表没有「必填」列**，无法区分必填与可选。
    本契约：一级分组全必填，组内字段除写死值外不强制（见 §5.2）。
20. **§3.4 `invoice.default_type` 标为 `enum` 但未给枚举值**。
    本契约：按 `string` 校验，不猜取值。
21. **§3.4 花括号中的具体值（`enabled:true`、`media_count:2`、`freeze_after_days:14` 等）未说明是固定值还是默认值**。
    本契约：仅把带「必须 / 固定 / 只增不改」语义的值设为 `const`，其余按类型。
22. **§3.4 `security.config_signature` 只有 `required` / `algo` / `key_ref` / `signed_at`，没有签名值字段**：签名放在配置文件的哪个位置、用什么编码，均未定义。
    本契约：不新增字段，签名载体留待实现时明确。
23. **§3.5 错误码表是「示例」而非全量**，且 `LM-4xx` / `LM-5xx` 是族通配，无法枚举。
    本契约：只按「前缀族 + 编号形态」校验，不做全码白名单。
24. **§3.7 `user_id` 说「兑换时必须一致」，`redeemed_by` 又允许与 `user_id` 不同**（代点场景）。
    本契约：不一致时不直接拒，改为强制 `redeem_mode=proxy` + `proxy_reason` 留痕。
25. **§3.7 `issued_by` 说明写「`manual` 通道必填」，但整行又标为必填**。
    本契约：所有来源都要求必填（取更严解释）。
26. **§3.7 `ticket_id` 「随机 ≥128bit，不可猜」没有给编码与长度**。
    本契约：用 `minLength: 22`（base64url 128bit 下界）作代理校验，不锁定字符集。
27. **§3.7 TTL「5 分钟」未说明是精确 300 秒还是上限**。
    本契约：按 `0 < Δ ≤ 300` 秒校验。
28. **§3.7 「撤销立即失效」可批量置 `revoked`，但未说明已 `redeemed` 的票是否随之 `revoked`**。
    本契约：允许 `revoked` 与兑换字段共存，仅在 `issued` 状态禁止兑换字段。
29. **§3.2 `lock_owner` 要求「记录 `chat_id` 与 `user_id`」，但类型是 `string`，格式未定义**。
    本契约：只校验字符串，不校验内部格式，避免凭空造格式。
30. **§3.3 `ticket.channel`、`relogin.result`、`degrade_policy` 未给枚举或取值规范**。
    本契约：均按 `string`，不猜枚举。

## 7. 明确不做（避免越界）

- 不实现状态机执行、锁的存取、库触发器、`org_id` 不可变的实际拦截；只提供 `validate_task_update` 供上层调用。
- 不实现 §3.6 脱敏算法本身，只对「敏感字段不得出现」做结构拦截。
- 不校验金额算术一致性（系数关系文档未写，见清单第 12 条）。
- 不实现 MCP 工具 schema（§2.3 的 11 个工具属 M3 契约，不在第 3 章范围）。
- 不校验 `Config` 签名值真伪（签名载体未定义，见清单第 22 条）。

## 8. 自检记录

- `python -m pytest -q tests`：**117 passed**。
- 五份 schema 均通过 `Draft202012Validator.check_schema()`。
- `python -m contracts.validator` 对合法样例返回 0，对缺字段样例返回 1 并打印 JSON Pointer + 中文原因。
