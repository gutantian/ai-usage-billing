# 架构与设计说明

## 1. 目标与边界

**目标**：在本地以最小依赖运行一套可测试、可维护的多租户 AI 用量计费系统，完整覆盖：

- 多租户与 API Key 认证、吊销、租户隔离；
- 版本化价目表与基于快照的预授权/捕获；
- 精确到 nano-USD 的 Token / GPU 秒计费；
- 幂等的用量事件入账、余额充值与调账；
- 低余额、余额不足、透支告警及自动恢复；
- 只追加账本、对账校验、控制台与本地化运维工具。

**非目标（本仓库当前不包含）**：真实模型推理服务、vLLM 集群、K8s 网络策略与多集群治理、Prometheus/Grafana 部署、Terraform 云资源、推理服务流量割接脚本。这些属于后续平台化阶段，衔接方式见 `docs/iac.md`。

## 2. 组件

```text
app/
├── main.py            FastAPI 装配：CORS、请求日志/Request-ID 中间件、异常处理器、静态控制台
├── routers/
│   ├── admin.py       /admin/v1/*   管理端（租户、价目表、充值调账、告警、对账、维护）
│   ├── tenant.py      /v1/*         租户运行时（余额、预授权、捕获、释放、用量事件、账单）
│   └── health.py      /healthz /readyz
├── services/
│   ├── accounts.py    租户、API Key 签发/认证/吊销、充值、调账
│   ├── pricing.py     价目表创建/激活/查询、计价与预授权估算
│   ├── billing.py     预授权、捕获、释放、过期、批量用量事件、列表与总览、账单
│   ├── wallet.py      钱包行锁、账本记账唯一入口、告警去重与自动恢复
│   └── reconciliation.py 只读对账
├── models.py          SQLAlchemy 2.0 模型
├── schemas.py         Pydantic v2 请求校验
├── serializers.py     响应序列化（nano + USD 字符串）
├── money.py           Decimal ↔ nano 转换、向上取整、格式化
├── database.py        Engine/Session、SQLite WAL + BEGIN IMMEDIATE
├── seed_data.py       默认价目表
├── cli.py             运维命令行
├── mock_gateway.py    OpenAI 风格 Mock 网关（预授权→推理→捕获）
└── static/index.html  原生 HTML 控制台
integrations/litellm/  LiteLLM success 回调、本地 spool 与重放 CLI
```

请求链路：

1. 中间件为每个请求生成/透传 `X-Request-ID` 并记录耗时日志；未捕获异常返回统一 JSON 错误结构。
2. 管理端中间件/依赖校验 `X-Admin-Token`（或管理员 Bearer Token），失败 401 `invalid_admin_token`。
3. 租户依赖解析 `Authorization: Bearer sk_bill_...`，对 Key 做 SHA-256 后查 `api_keys`；不存在/已吊销 401 `invalid_api_key`，租户被暂停 403 `tenant_suspended`。
4. 路由层只做参数解析与事务边界；业务规则全部位于 `services`。

## 3. 数据模型

数据库同时兼容 SQLite 与 PostgreSQL；以下均为逻辑模型，迁移由 Alembic 管理。

| 表 | 关键字段 | 约束 / 索引 | 说明 |
|---|---|---|---|
| `tenants` | `id`, `name`, `slug`, `status(active/suspended)`, `created_at` | `slug UNIQUE` | 租户主体 |
| `api_keys` | `id`, `tenant_id`, `name`, `key_prefix`, `key_hash`, `active`, `created_at`, `revoked_at` | `key_hash UNIQUE`；`tenant_id` 索引 | 仅存 SHA-256，明文只在签发响应出现一次 |
| `price_books` | `id`, `version`, `name`, `note`, `status(draft/active/archived)`, `created_at`, `activated_at` | `version UNIQUE` | 每次发布递增版本号 |
| `price_items` | `id`, `price_book_id`, `model`, `meter`, `unit_quantity`, `unit_price_nano` | `(price_book_id, model, meter) UNIQUE` | `unit_price_nano` 为每个 `unit_quantity` 的价格（nano） |
| `wallets` | `id`, `tenant_id`, `currency`, `balance_nano`, `frozen_nano`, `credit_limit_nano`, `low_balance_threshold_nano`, `updated_at` | `tenant_id UNIQUE` | `balance_nano` 可为负；`frozen_nano ≥ 0` |
| `ledger_entries` | `id`, `wallet_id`, `tenant_id`, `entry_type(topup/adjustment/usage)`, `amount_nano`, `balance_after_nano`, `reference_type`, `reference_id`, `idempotency_key`, `description`, `metadata`, `created_at` | `idempotency_key UNIQUE`；`(wallet_id, created_at)`、`(tenant_id, created_at)` 索引 | 只追加；`amount_nano` 入账为正、扣费为负 |
| `reservations` | `id`, `tenant_id`, `wallet_id`, `price_book_id`, `price_book_version`, `model`, `amount_nano`, `actual_amount_nano`, `status`, `request_key`, `estimated_input_tokens`, `max_output_tokens`, `estimated_gpu_seconds`, `usage_event_id`, `expires_at`, `created_at`, `updated_at` | `(tenant_id, request_key) UNIQUE`；`(tenant_id, status)`、`expires_at` 索引 | `amount_nano` 为冻结估算额；`actual_amount_nano` 为捕获实收额 |
| `usage_events` | `id`, `tenant_id`, `event_id`, `source(api/reservation)`, `status(received/billed/rejected/failed)`, `model`, `input_tokens`, `output_tokens`, `gpu_seconds`, `price_book_id`, `price_book_version`, `amount_nano`, `reservation_id`, `ledger_entry_id`, `error`, `occurred_at`, `processed_at`, `created_at`, `metadata` | `(tenant_id, event_id) UNIQUE`；`(tenant_id, occurred_at)`、`(tenant_id, status)`、`reservation_id` 索引 | `amount_nano` 在 `rejected` 时记录应扣金额，`failed` 时为 0 |
| `alerts` | `id`, `tenant_id`, `type(low_balance/insufficient_funds/overdraft)`, `status(open/resolved)`, `message`, `available_nano`, `threshold_nano`, `metadata`, `created_at`, `resolved_at` | `(tenant_id, status)` 索引 | 同类型同租户最多一条 open |
| `idempotency_records` | 用于充值/调账幂等：key、租户、操作类型、参数摘要、结果引用 | 唯一键 | 重放返回第一次结果；参数不同返回冲突（详见 `app/services/accounts.py` 与迁移脚本） |

## 4. 金额与计价

- `money.py`：`1 USD = 1_000_000_000 nano`；API 入参 `Decimal` 最多 9 位小数；出参同时给整数 `*_nano` 与十进制字符串 `*_usd`。
- 单项费用：`ceil(quantity * unit_price_nano / unit_quantity)`，使用整数运算 `-(-a // b)` 实现，避免浮点。
- 多计量项：各计量项独立取整后求和；`usage_events.amount_nano` 等于账本 `usage` 分录绝对值，分录 `metadata.lines` 保存各计量项明细。
- 价目表版本：
  - 创建时 `version = max(version) + 1`（在事务内），状态 `draft`；
  - 激活时把其他 `active` 置为 `archived`，当前置为 `active` 并写 `activated_at`；已 `active` 重复激活幂等；已 `archived` 返回 409 `price_book_not_draft`。
- 预授权估算：`estimated = cost(price_book, model, input_tokens, max_output_tokens, gpu_seconds)`；若估算为 0 也允许冻结 0（不占额度），捕获时仍按实际用量计费。

## 5. 事务与并发控制

### 5.1 连接层

- SQLite：`PRAGMA journal_mode=WAL`、`busy_timeout=30000`、`foreign_keys=ON`；SQLAlchemy `begin` 事件发送 `BEGIN IMMEDIATE`，让所有写事务在开始时就获得写锁，从而串行化。
- PostgreSQL：同一套代码不做 `BEGIN IMMEDIATE`；写钱包/预授权时用 `SELECT ... FOR UPDATE`（`wallet.lock_wallet`、`get_reservation_for_update` 等）锁定行。
- 两层保障：应用层锁/串行事务 + 数据库唯一约束（`uq_usage_event_id`、`uq_reservation_request_key`、`ledger_entries.idempotency_key`、`uq_price_item`）兜底。

### 5.2 写路径原则

- 所有余额变动必须经过 `wallet.record_ledger_entry`，它更新 `wallets.balance_nano`、写不可变账本分录并调用 `refresh_balance_alerts`。
- 异常时事务整体回滚；但对需要"失败也留痕"的场景（如余额不足 402 的告警、过期释放），服务层会先 flush 并在路由层捕获 `BillingError` 后 `commit()` 再抛出，确保告警落库。
- 批量用量事件逐条独立处理：失败/拒绝不写入账本；业务失败以 `usage_events.failed/rejected` 落库；只有数据库层异常导致整批回滚。
- 捕获时 `meter_not_priced` 等异常会让捕获事务回滚，预授权保持 `held`（与用量事件接口的 `failed` 语义不同）。

### 5.3 并发验证

`tests/test_concurrency.py` 使用 8 个线程 + `Barrier` 同时入账：

- 8 个不同 `event_id` 的用量事件全部成功，余额精确减少 `8 × 费用`，账本 8 条，对账通过；
- 8 个相同 `event_id` 的并发事件只有 1 个 `duplicate=false`，其余 7 个 `duplicate=true`，只扣费一次。

## 6. 状态机

### 6.1 预授权

```mermaid
stateDiagram-v2
    [*] --> held: authorize 成功冻结
    held --> captured: capture / 用量事件携带 reservation_id
    held --> released: release
    held --> expired: 过期后惰性/批量释放
    expired --> captured: 过期后仍可捕获（按实际用量计费）
    released --> released: 重复 release 幂等
    captured --> captured: 重复 capture（同 event_id 或无 event_id）幂等
```

- 只能从 `held` 捕获/释放；`expired` 仅允许捕获；`released` 只接受释放（幂等）；`captured` 只接受幂等捕获。
- `captured` 后再次携带不同 `event_id` 捕获返回 409 `reservation_already_captured`。
- 捕获时将预授权冻结额从 `wallets.frozen_nano` 扣除，实际费用按预授权价目表快照计算并写账本。
- 过期释放不写账本、不改变 `balance_nano`，只减少 `frozen_nano` 并把状态置 `expired`。

### 6.2 用量事件

```mermaid
stateDiagram-v2
    [*] --> billed: 计价成功且可用额度足够
    [*] --> rejected: 计价成功但可用额度不足
    [*] --> failed: 无 active 价目表/模型未定价/计量未定价/预留不匹配等
    rejected --> billed: 充值/调账后相同 event_id 重试
    failed --> billed: 激活新价目表或修复后相同 event_id 重试
    billed --> billed: 重复提交返回原结果 duplicate=true
```

- `rejected` 不写账本、不扣款，但保留应扣金额并触达 `insufficient_funds` 告警；重试成功复用同一数据库行（`id` 不变）。
- `billed` 事件永不重新计价，重复提交不覆盖原始字段。
- 携带 `reservation_id` 的事件若预留校验失败也记为 `failed`，但不影响预授权状态。

### 6.3 告警

```mermaid
stateDiagram-v2
    [*] --> open: 条件触发/拦截
    open --> resolved: 条件恢复（充值、调账、阈值变更）或人工 resolve
    resolved --> open: 再次触发时创建新告警行
```

- `low_balance`：`threshold_nano > 0` 且 `available_nano <= threshold_nano`；否则自动 resolve。
- `insufficient_funds`：在预授权 402 或用量事件 `rejected` 时创建/更新；同类型 open 告警的 `metadata.required_nano` 取历史最大值；当 `available_nano >= required_nano` 时自动 resolve。
- `overdraft`：`balance_nano < -credit_limit_nano`；恢复后自动 resolve。

## 7. 幂等设计

| 场景 | 幂等键 | 重复提交行为 |
|---|---|---|
| 用量事件 | `(tenant_id, event_id)` | 已 `billed` 返回原事件 + `duplicate=true`；`rejected/failed` 允许重试并复用行 |
| 预授权 | `(tenant_id, request_key)`（来自 `Idempotency-Key`） | 同 key 同模型返回原预授权 + `idempotent_replay=true`；同 key 不同模型 409 |
| 捕获 | 预授权状态 | 已捕获：无/同 `event_id` 返回原结果 + `idempotent_replay=true`；不同 `event_id` 409 |
| 释放 | 预授权状态 | 已释放/已过期返回 200 + `idempotent_replay=true` |
| 充值/调账 | `Idempotency-Key` | 同 key 同参数返回原账本分录 + `idempotent_replay=true`；同 key 不同参数 409 |
| 账单分录 | `ledger_entries.idempotency_key` | 数据库唯一约束兜底，`record_ledger_entry` 检测已存在则原样返回 |

幂等键校验：请求头 `Idempotency-Key` 1–128 字符，非法返回 400；充值/调账的幂等键在服务端会带上前缀命名空间后存储，冲突检测基于参数摘要。

## 8. 对账定义

`app/services/reconciliation.py` 只读检查以下不变量，逐租户输出 `balance_nano`、`ledger_sum_nano`、`frozen_nano`、`held_reservations_amount_nano`、`billed_usage_nano` 等：

| 检查 | 触发条件 | issue code |
|---|---|---|
| 钱包余额 | `wallets.balance_nano != SUM(ledger_entries.amount_nano)` | `balance_mismatch`（带 `diff_nano`） |
| 冻结额 | `wallets.frozen_nano != SUM(held reservations.amount_nano)` | `frozen_mismatch` |
| 已计费用量 | 已 `billed` 事件 `amount_nano !=` 对应 `ledger` 用量分录绝对值（及分录求和） | `usage_amount_mismatch` |
| 预授权状态 | `held` 预授权但已过期未释放等异常 | 对应 issue（见实现） |

- 任何 issue 令 `ok=false`、CLI 退出码 1、HTTP 返回 200 但 `ok=false`。
- 钱包允许在信用额度内为负；`overdraft` 等运营风险作为 `warnings` 输出，不影响 `ok`。

## 9. 安全与隔离

- API Key 明文只在创建响应出现一次；列表仅返回 `key_prefix`（前 16 字符），数据库不存明文。
- 租户端所有按 ID 查询（预授权、捕获、释放）都带 `tenant_id` 条件；跨租户访问返回 404 `reservation_not_found`，不泄露资源存在性；跨租户引用预授权上报用量只在本租户留下 `failed` 事件。
- 管理员 Token 与租户 Key 使用不同认证头/路径；管理端路由统一挂管理员依赖。
- 数据库层外键开启（SQLite `PRAGMA foreign_keys=ON`），关键唯一约束由迁移脚本创建。

## 10. 扩展点

- **计时任务**：当前过期释放为请求触发的惰性释放 + 维护接口/CLI；可加 APScheduler/CronJob 周期调用。
- **PostgreSQL 规模化**：已支持 `psycopg`；大表可按月分区，账本追加写入可接分区或归档表。
- **指标**：在中间件/服务层埋点导出 Prometheus 指标（请求延迟、计费延迟、402/409/503 计数、告警数、对账失败数）。
- **消息队列**：用量事件当前同步批处理；高吞吐场景可在入口接入 Kafka/Redis Stream，由消费者调用同一幂等服务。
- **网关集成**：LiteLLM 回调与 Mock 网关已提供两种模式（事后上报 vs 事前预授权），真实部署可将 `authorize -> 推理 -> capture` 放入网关插件。
