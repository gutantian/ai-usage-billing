# AI 用量计费平台（Token + GPU 秒）

[![CI](https://github.com/gutantian/ai-usage-billing/actions/workflows/ci.yml/badge.svg)](https://github.com/gutantian/ai-usage-billing/actions/workflows/ci.yml)

一套本地可运行、可测试、可维护的多租户 AI 用量计费系统：**模型网关 → 用量采集 → 版本化价目表 → 钱包与只追加账本 → 预授权冻结/捕获/释放 → 幂等入账 → 余额预警 → 对账 → 控制台**。

默认零依赖使用 SQLite 启动，同一套代码可切换到 PostgreSQL；同时提供 LiteLLM 用量回调、Mock OpenAI 风格网关、Docker Compose 与 Helm Chart。

> 需求来源与完整项目愿景见 `计费系统.md`；其中 IaC/K8s/迁移割接方向详见 `docs/iac.md`。

---

## 1. 快速开始（SQLite，约 1 分钟）

前置：Python ≥ 3.11（开发环境 Python 3.12）与 [uv](https://docs.astral.sh/uv/)。

```powershell
cd jifei_project
uv sync --dev --extra postgres

# 1) 迁移数据库 + 写入默认价目表(v1)、演示租户 demo 和三条示例用量（幂等）
uv run python -m app.cli seed

# 2) 启动服务（先自动执行 Alembic 迁移）
uv run python -m app.cli serve --host 127.0.0.1 --port 8000
# 或开发热重载
uv run python -m app.cli serve --reload
```

打开 <http://127.0.0.1:8000/>：

- 控制台默认预填管理员 Token：`dev-admin-token-change-me`（可用 `BILLING_ADMIN_TOKEN` 覆盖，**部署前必须修改**）。
- Swagger：<http://127.0.0.1:8000/docs>
- 健康检查：`/healthz`（存活）、`/readyz`（DB 就绪）
- `seed` 会打印 demo 租户的明文 API Key（仅显示一次；重复执行不会重新签发，需新 Key 用 `new-key`）。

想要**零配置端到端演示**（临时 SQLite + 真实 HTTP 服务 + Mock 网关，不污染 `data/billing.db`）：

```powershell
uv run python scripts/demo_flow.py
```

输出依次展示：创建租户 → 充值 → 预授权冻结/释放 → Mock 网关调用（内部预授权 + 捕获）→ 直接用量事件入账（Token + GPU 秒）→ 重复 `event_id` 幂等 → 账单与对账通过。

### 常用 CLI

```powershell
uv run python -m app.cli init-db                         # Alembic upgrade head
uv run python -m app.cli seed                            # 默认价目表 + demo 数据（幂等）
uv run python -m app.cli create-tenant --name "Acme AI" --slug acme --recharge 50 --credit-limit 20
uv run python -m app.cli new-key --slug acme --name ci-key
uv run python -m app.cli reconcile --slug acme           # 异常时退出码 1
uv run python -m app.cli expire-reservations             # 批量释放过期预授权
```

---

## 2. 功能总览

| 能力 | 说明 |
|---|---|
| 多租户与 API Key | 租户 `active/suspended`；API Key 仅存 SHA-256 摘要与 `key_prefix`，明文仅签发时返回一次；可按 Key 吊销；租户数据完全隔离 |
| 版本化价目表 | `draft → active → archived`；同一时刻仅一个 active；历史版本归档；调价即新建版本并激活 |
| 精确金额 | 所有金额用 **nano-USD 整数**（1 USD = 1,000,000,000 nano）存储与计算，输出十进制字符串，无浮点误差 |
| 多计量维度 | `input_tokens`、`output_tokens`、`gpu_seconds`；单事件可同时包含多维度并合并扣费 |
| 预授权 | 调用前按当前 active 价目表估算并冻结额度；`Idempotency-Key` 幂等；支持 TTL 自动过期 |
| 捕获/释放 | 按**预授权时冻结的价目表版本快照**结算实际用量；重复捕获/释放幂等；已捕获/释放后冲突返回 409 |
| 直接用量入账 | 批内逐条处理，`(tenant_id, event_id)` 幂等；支持 `reserved` 事件携带 `reservation_id` 完成捕获 |
| 账本 | 只追加 `ledger_entries`，保存变动前后余额、分录类型、引用对象、价目明细；支持幂等键防重 |
| 余额/信用/预警 | `available = balance - frozen + credit_limit`；告警类型 `low_balance`、`insufficient_funds`、`overdraft`，自动生成与恢复 |
| 对账 | 在线检查：钱包余额 = 账本求和、冻结额 = held 预授权之和、已计费用量金额与账本分录一致；输出 `issues/warnings` |
| 控制台 | 原生 HTML 单页：总览、租户钱包与快速充值、价目表、告警处理、最近用量、对账 |
| 集成 | LiteLLM 回调（本地 spool + 幂等重放）、Mock OpenAI 兼容网关（预授权→推理→捕获） |
| 交付 | Alembic 迁移、59 个 pytest 用例、Dockerfile、docker-compose（PostgreSQL + 可选网关）、Helm Chart、Makefile、文档 |

---

## 3. 架构

```text
                         ┌──────────────────────────────┐
 业务调用方 ──Bearer Key──▶│  模型网关 / LiteLLM / Mock 网关 │
                         └───────┬─────────────┬────────┘
                    预授权/捕获   │             │ 用量事件(异步/直报)
                                 ▼             ▼
 ┌──────────────────────────────────────────────────────────────────┐
 │ FastAPI 计费服务  app/main.py                                      │
 │  /admin/v1/*  (X-Admin-Token)   /v1/billing/*  /v1/usage/events    │
 │  ┌────────────┬────────────┬─────────────┬─────────────────────┐ │
 │  │ accounts   │ pricing    │ billing     │ wallet              │ │
 │  │ 租户/Key    │ 价目表      │ 预授权/捕获  │ 记账/告警/幂等        │ │
 │  └────────────┴────────────┴─────────────┴─────────────────────┘ │
 │  reconciliation（只读对账）   services 层统一开启写事务              │
 └───────────────────────────────┬──────────────────────────────────┘
                                 ▼
          SQLite（默认，WAL + BEGIN IMMEDIATE） / PostgreSQL（SELECT … FOR UPDATE）
          表：tenants, api_keys, wallets, ledger_entries, price_books, price_items,
             reservations, usage_events, alerts, idempotency_records
```

更详细的数据模型、并发控制与状态机见 [`docs/architecture.md`](docs/architecture.md)。

---

## 4. 计费规则（务必阅读）

### 4.1 金额精度

- 所有金额以整数 **nano-USD** 存储：`$1.00 = 1_000_000_000 nano`。
- 输入输出使用 `Decimal` 并限制最多 9 位小数（即 1 nano），API 返回 `*_nano` 整数与 `*_usd` 十进制字符串两部分。
- 价目项：`(model, meter, unit_quantity, price_usd)`，表示**每 `unit_quantity` 个计量单位收费 `price_usd`**。
- 单项费用：`ceil(quantity × unit_price_nano / unit_quantity)`，**向上取整到 1 nano**；多计量项分别取整后求和。

示例默认价：`gpt-4o-mini` input `$0.15 / 1M`（每个 token = 150 nano），output `$0.60 / 1M`（600 nano）；`gpu-a100-80g` `$2.00 / 3600 秒`（60 秒 ≈ `33_333_334 nano`）。默认价目表见 `app/seed_data.py`：

| 模型 | input_tokens /1M | output_tokens /1M | gpu_seconds |
|---|---:|---:|---:|
| `gpt-4o-mini` | $0.15 | $0.60 | — |
| `gpt-4o` | $2.50 | $10.00 | — |
| `text-embedding-3-small` | $0.02 | — | — |
| `llama-3.1-70b-gpu` | $0.20 | $0.60 | $0.50 / 3600 秒 |
| `gpu-a100-80g` | — | — | $2.00 / 3600 秒 |

### 4.2 价目表版本

- 新建价目表为 `draft`，不会影响计费；`POST /admin/v1/price-books/{id}/activate` 将其设为 `active`，原 active 变为 `archived`。
- 计费读取当前 active 版本；若不存在 active 版本，预授权返回 503 `no_active_price_book`，用量事件记为 `failed`。
- 预授权记录 `price_book_id/version` 快照；之后的捕获（包括通过用量事件携带 `reservation_id` 捕获）**始终按冻结时的价目表版本计价**。
- 模型未定价 → `model_not_priced`；模型已定价但某计量项缺失 → `meter_not_priced`（例如对 embedding 模型上报 `output_tokens`）。

### 4.3 预授权估算与冻结

- `input_tokens` 默认 0；`max_output_tokens` 未传时使用 `BILLING_DEFAULT_MAX_OUTPUT_TOKENS`（默认 1024）；`gpu_seconds` 未传时：若模型定价了 `gpu_seconds` 则使用 `BILLING_DEFAULT_GPU_ESTIMATE_SECONDS`（默认 60），否则 0。
- 冻结金额 = 按 active 价目表估算的输入 + 输出 + GPU 费用之和（同样逐项向上取整）。
- 冻结不写账本，只增加钱包 `frozen_nano`；可用额度 `available_nano = balance_nano - frozen_nano + credit_limit_nano`。
- 冻结前校验 `available_nano ≥ amount_nano`，不足返回 **402 `insufficient_funds`**，同时记录/刷新 `insufficient_funds` 告警（保存本次失败前已提交并生成告警）。
- 请求头 `Idempotency-Key` 可选（≤128 字符）：同一租户同 key 且同模型返回原预授权并标记 `idempotent_replay=true`，不重复冻结；同 key 但不同模型返回 409 `idempotency_key_conflict`。

### 4.4 捕获、释放与过期

- 捕获时按实际 `input_tokens/output_tokens/gpu_seconds` 和预授权价目表快照计算实际费用，释放该笔冻结并扣除实际金额。**实际费用可高于或低于冻结额**：系统按实际用量扣费，因此可能产生透支，不因差额拒绝已交付用量。
- 捕获成功生成一条 `usage_events`（`source="reservation"`），默认 `event_id="capture:{reservation_id}"`；也可显式传 `event_id`。
- 同一预授权重复捕获/释放：
  - 已捕获 + 无 `event_id` 或 `event_id` 与首次相同 → 幂等返回首次结果（`idempotent_replay=true`），不重复扣费；
  - 已捕获 + 不同 `event_id` → 409 `reservation_already_captured`；
  - 已释放后再释放 → 幂等；已释放后捕获 → 409 `reservation_released`。
- 预授权过期（`expires_at` 到点）：在任意涉及该租户钱包/预授权/对账/总览的读写请求时**惰性释放**（变为 `expired`，归还冻结）；也可用 `POST /admin/v1/maintenance/expire-reservations` 或 CLI 批量释放。
- **过期后捕获**：在过期预授权上直接捕获（或携带其 `reservation_id` 上报用量事件）仍会按实际用量与原价目表版本计费，允许余额变为负数并触发 `overdraft` 告警。

### 4.5 用量事件（`POST /v1/usage/events`）

- 请求体 `{"events":[...]}`，单批 1–500 条；任一事件字段非法整批 422，不入账；批内非法业务状态（未定价/余额不足）则逐条记录，不影响同批其他事件。
- 幂等键 `(tenant_id, event_id)`：
  - 已 `billed`：再次提交返回原事件并带 `duplicate=true`，不重复扣费、不覆盖原字段；
  - 初次计费：校验可用额度，足够则 `billed` 并追加账本分录；不足则事件标记 `rejected`、`error="insufficient_funds"`，记录 `amount_nano`（应扣金额）但不扣款、不写账本，并生成/刷新 `insufficient_funds` 告警；
  - 业务失败（未知模型/未定价计量/信用额度不足导致负数超限等）标记 `failed` 与对应 `error`，不扣款、不写账本；
  - `rejected` / `failed` 事件可在问题修复（充值、新增并激活价目表）后以**相同 `event_id`** 重试：复用原事件行，成功后变为 `billed`、`error=null` 并扣费（`duplicate=false`）。
- 携带 `reservation_id` 时尝试捕获该预授权：模型必须匹配（否则 `failed` / `model_mismatch`）；预授权不存在 → `reservation_not_found`；已捕获 → `reservation_already_captured`；已释放 → `reservation_released`。过期预授权仍可被事件捕获并按原价目表结算；失败事件不会破坏预授权状态。
- 响应：`{"results":[{"event":{...},"duplicate":false}, ...],"summary":{"total","billed","duplicate","rejected","failed"}}`。
- 捕获接口中对未定价计量（`meter_not_priced`）的失败会**回滚整个捕获事务**，预授权保持 `held`；用量事件接口中的业务失败则落库为 `failed` 事件。

### 4.6 钱包、信用额度与告警

- 账本分录类型：`topup`（充值）、`adjustment`（调账，正负均可）、`usage`（用量扣费，负数）。
- 调账受信用额度约束：调整后余额不得低于 `-credit_limit_nano`，否则 409 `adjustment_exceeds_credit_limit`。
- 充值/调账支持请求头 `Idempotency-Key`（同 key 同参数幂等重放，不同参数 409 `idempotency_key_conflict`；调整金额 0 被拒绝）。
- 告警类型：
  - `low_balance`：可用额度 ≤ `low_balance_threshold_nano`（阈值在租户创建时默认取 `BILLING_LOW_BALANCE_DEFAULT_USD`；可 PATCH 为 `null` 关闭该租户低余额告警）；
  - `insufficient_funds`：预授权或直接用量事件因可用额度不足被拒/拦截，告警 metadata 记录 `required_nano`/`available_nano`，同一未恢复告警保留最大 `required_nano`；
  - `overdraft`：捕获后钱包余额为负（实际用量超过可用额度）。
- 同一类型未恢复（open）告警只保留一条；条件恢复（如充值后可用额度高于阈值）时自动置为 `resolved` 并记录 `resolved_at`；再次触发会生成新告警。管理员可手动 `POST /admin/v1/alerts/{id}/resolve`。

---

## 5. API 速查

认证：管理端使用 `X-Admin-Token: <token>`（或 `Authorization: Bearer <token>`）；租户运行时使用 `Authorization: Bearer sk_bill_...`。所有错误统一为：

```json
{"error": {"code": "insufficient_funds", "message": "...", "details": {}}}
```

错误码与 HTTP 状态：`validation_error` 422、`invalid_admin_token`/`invalid_api_key` 401、`tenant_suspended` 403、`*_not_found` 404、`insufficient_funds` 402、`idempotency_key_conflict`/`slug_taken`/`reservation_already_captured`/`reservation_released`/`price_book_not_draft`/`adjustment_exceeds_credit_limit` 409、`no_active_price_book` 503、`model_not_priced`/`meter_not_priced` 422。用量事件业务失败（如 `model_mismatch`、`reservation_not_found` 等）记录在事件的 `error` 字段中而非 HTTP 错误；实际 `error.code` 与 HTTP 状态以 `app/errors.py` 及各 service 抛出值为准，可查 `/openapi.json` 与测试用例。

### 管理端 `/admin/v1`（`X-Admin-Token`）

| 方法与路径 | 作用 |
|---|---|
| `POST /tenants` / `GET /tenants` / `GET /tenants/{id}` / `PATCH /tenants/{id}` | 创建（可同时签发首个 Key）、列表、详情、更新（名称、状态、信用额度、低余额阈值 `null` 关闭） |
| `POST /tenants/{id}/keys` / `GET /tenants/{id}/keys` / `DELETE /tenants/{id}/keys/{key_id}` | 签发新 Key（明文仅返回一次）、列表（仅前缀）、吊销 |
| `POST /tenants/{id}/wallet/recharge` | 充值 `{amount_usd, description}`，支持 `Idempotency-Key` |
| `POST /tenants/{id}/wallet/adjust` | 调账 `{amount_usd, description}`（可正可负，不得为 0），支持 `Idempotency-Key` |
| `GET /tenants/{id}/wallet` | 钱包快照 |
| `GET /tenants/{id}/ledger`、`/usage`、`/reservations`、`/alerts`、`/statement` | 租户账本、用量事件、预授权、告警、账单汇总（支持过滤/分页/时间范围） |
| `POST /price-books` / `GET /price-books` / `GET /price-books/active` / `GET /price-books/{id}` / `POST /price-books/{id}/activate` | 价目表版本管理 |
| `GET /alerts` / `POST /alerts/{id}/resolve` | 全局告警列表（可按状态/租户/类型过滤）、手动恢复 |
| `GET /overview` | 控制台总览（顺带释放过期预授权） |
| `GET /reconciliation?tenant_id=` | 对账检查（可指定单租户） |
| `POST /maintenance/expire-reservations` | 批量释放过期预授权，返回 `{"expired": n}` |

### 租户端 `/v1`（租户 API Key）

| 方法与路径 | 作用 |
|---|---|
| `GET /billing/balance` | 余额、冻结、可用、信用额度、阈值 |
| `GET /billing/prices` | 当前 active 价目表 |
| `POST /billing/authorize` | 预授权冻结（可选 `Idempotency-Key`） |
| `POST /billing/reservations/{id}/capture` | 捕获结算（实际用量） |
| `POST /billing/reservations/{id}/release` | 释放冻结（幂等，含已过期/已释放） |
| `GET /billing/reservations`、`GET /billing/reservations/{id}` | 预授权列表/详情 |
| `POST /usage/events` | 批量用量事件（幂等入账 / 捕获预留） |
| `GET /billing/usage`、`GET /billing/ledger` | 用量事件与账本流水（过滤、分页） |
| `GET /billing/alerts` | 本租户告警 |
| `GET /billing/statement?start=&end=` | 账单汇总：用量按模型聚合 + 账本资金流汇总（默认近 30 天） |

分页参数统一 `limit`（1–200）与 `offset`；列表返回 `{"items":[...],"count":n}`。更完整的字段与 curl 示例见 [`docs/api.md`](docs/api.md)。

---

## 6. 最小 curl 流程

```bash
BASE=http://127.0.0.1:8000
ADMIN=dev-admin-token-change-me

# 1) 创建租户（返回 raw_api_key，仅此一次）
curl -s -X POST $BASE/admin/v1/tenants \
  -H "X-Admin-Token: $ADMIN" -H "Content-Type: application/json" \
  -d '{"name":"Acme AI","slug":"acme"}'

# 2) 充值 $50（幂等）
curl -s -X POST $BASE/admin/v1/tenants/$TENANT_ID/wallet/recharge \
  -H "X-Admin-Token: $ADMIN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: topup-acme-001" \
  -d '{"amount_usd":"50.00","description":"initial credit"}'

# 3) 预授权冻结（gpt-4o-mini: 1000 input + 最多 100 output = $0.00021）
curl -s -X POST $BASE/v1/billing/authorize \
  -H "Authorization: Bearer $TENANT_KEY" -H "Content-Type: application/json" \
  -d '{"model":"gpt-4o-mini","input_tokens":1000,"max_output_tokens":100}'

# 4) 捕获（实际 1000 input + 50 output = $0.00018）
curl -s -X POST $BASE/v1/billing/reservations/$RES_ID/capture \
  -H "Authorization: Bearer $TENANT_KEY" -H "Content-Type: application/json" \
  -d '{"input_tokens":1000,"output_tokens":50,"event_id":"call-001"}'

# 5) 批量直接用量事件（含 GPU 秒），重复提交同一 event_id 幂等
curl -s -X POST $BASE/v1/usage/events \
  -H "Authorization: Bearer $TENANT_KEY" -H "Content-Type: application/json" \
  -d '{"events":[{"event_id":"gpu-001","model":"llama-3.1-70b-gpu","input_tokens":900,"output_tokens":260,"gpu_seconds":42}]}'

# 6) 对账
curl -s $BASE/admin/v1/reconciliation -H "X-Admin-Token: $ADMIN"
```

---

## 7. 配置（环境变量，全部以 `BILLING_` 开头）

复制 `.env.example` 为 `.env` 即可；也支持进程环境变量。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `BILLING_DATABASE_URL` | `sqlite:///<项目>/data/billing.db` | SQLAlchemy URL；PostgreSQL 示例 `postgresql+psycopg://billing:billing@localhost:5432/billing` |
| `BILLING_ADMIN_TOKEN` | `dev-admin-token-change-me` | 管理端 Token，生产必须覆盖 |
| `BILLING_DEFAULT_MAX_OUTPUT_TOKENS` | `1024` | 预授权未传 `max_output_tokens` 时的估算值 |
| `BILLING_DEFAULT_GPU_ESTIMATE_SECONDS` | `60` | 预授权未传 `gpu_seconds` 且模型定价 GPU 时的估算值 |
| `BILLING_LOW_BALANCE_DEFAULT_USD` | `5.00` | 新租户默认低余额告警阈值（设为空/关闭需在创建或 PATCH 时传 `null`） |
| `BILLING_RESERVATION_TTL_SECONDS` | `600` | 预授权默认有效期（请求可传 `ttl_seconds` 1–86400 覆盖） |

SQLite 模式已启用 WAL、`busy_timeout`，写事务使用 `BEGIN IMMEDIATE` 串行化；PostgreSQL 模式写事务使用 `SELECT ... FOR UPDATE` 行锁。

---

## 8. LiteLLM 集成与 Mock 网关

### 8.1 LiteLLM 回调

`integrations/litellm/billing_callback.py` 提供鸭子类型的 `BillingCallback`（无需安装 litellm 即可导入/测试）：

```python
import litellm
from integrations.litellm.billing_callback import BillingCallback

litellm.callbacks = [
    BillingCallback(
        base_url="http://127.0.0.1:8000",  # 或环境变量 BILLING_BASE_URL
        api_key="sk_bill_xxx",             # 或环境变量 BILLING_API_KEY（租户 Key）
        spool_path="./data/litellm_spool.jsonl",
    )
]
```

- 每次成功调用在 `async_log_success_event` 中构造用量事件，`event_id = litellm_call_id`（重复上报由服务端幂等去重）。
- `metadata={"gpu_seconds": 37}` 会作为 GPU 秒计量上报（需该模型在价目表中定价了 `gpu_seconds`）。
- 网络异常、超时、HTTP 429/5xx 时事件追加到本地 JSONL spool，**不阻断模型调用主链路**；401/422 等确定性 4xx 只记日志不写 spool。
- 恢复后重放（同一 `event_id`，幂等）：

  ```powershell
  $env:BILLING_API_KEY="sk_bill_xxx"; $env:BILLING_BASE_URL="http://127.0.0.1:8000"
  uv run python -m integrations.litellm.replay_spool --spool data/litellm_spool.jsonl
  ```

### 8.2 Mock OpenAI 兼容网关

`app/mock_gateway.py`（`uv run python scripts/mock_gateway.py --port 8001`，或 `uvicorn app.mock_gateway:app --port 8001`）提供 `POST /v1/chat/completions`：

1. 估算 prompt tokens 与 `max_tokens`，调用计费服务 `POST /v1/billing/authorize` 冻结；余额不足直接返回 OpenAI 风格 402 `insufficient_funds`；
2. 模拟推理返回固定格式文本（非真实模型）；
3. 调用 `POST /v1/billing/reservations/{id}/capture` 按实际 token 结算，响应中附带 `billing` 字段与响应头 `X-Billing-Reservation-Id`、`X-Billing-Charged-USD`；
4. 支持 `Idempotency-Key` 重试幂等；请求头 `X-Mock-Fail: 1` 模拟上游推理失败并释放冻结（不扣费）。

---

## 9. 测试与质量

```powershell
uv run pytest -q
uv run pytest --cov=app --cov-report=term-missing
```

当前 59 个用例、整体覆盖率约 85%（`services` 层 90%+），覆盖：认证与租户隔离/越权、价目表版本与激活、精确计费与向上取整、GPU 秒、多计量事件、充值/调账幂等与冲突、信用额度、预授权/捕获/释放/过期与过期后捕获、用量事件幂等/重试/预留/失效状态、告警生命周期、对账异常注入、并发入账（8 线程独立事件与重复事件）、Mock 网关、LiteLLM 回调与 spool 重放、seed 幂等。

---

## 10. Docker / PostgreSQL / Helm

```powershell
# 构建镜像（本地标签与 Helm values 默认保持一致）
docker build -t ai-usage-billing:0.1.0 .

# Compose：计费服务 + PostgreSQL，并可选启动 Mock 网关
docker compose up -d --build
docker compose exec billing python -m app.cli seed
docker compose --profile gateway up -d --build
# 清理（含数据卷）
docker compose down -v
```

Kubernetes（Kind/K3s）+ Helm Chart 位于 `deploy/helm/billing/`，说明与操作步骤见 [`docs/iac.md`](docs/iac.md)；运维手册见 [`docs/operations.md`](docs/operations.md)。

### 本机已验证 / 未验证项（如实标注）

| 项 | 状态 | 证据 |
|---|---|---|
| 59 个 pytest 用例 + 85% 覆盖率 | ✅ 已验证 | `uv run pytest -q`、`uv run pytest --cov=app --cov-report=term -q` |
| `scripts/demo_flow.py` 真实 HTTP 端到端 | ✅ 已验证 | 输出 `DEMO FLOW OK ...`，退出码 0 |
| `docker compose config` 语法校验 | ✅ 已验证 | 退出码 0 |
| `docker build -t ai-usage-billing:0.1.0 .` | ✅ 已验证 | 镜像 `ai-usage-billing:0.1.0` 构建成功 |
| 镜像冒烟（SQLite、`/readyz`、`seed`、`/admin/v1/overview`） | ✅ 已验证 | 容器内 `seed` 后总览租户数 1、价目表 v1 |
| `helm lint` / `helm template`（Helm v3.16.4） | ✅ 已验证 | `1 chart(s) linted, 0 chart(s) failed`；`postgres.enabled=false` 外部库渲染正确 |
| `docker compose up` 含 PostgreSQL 16 容器 | ⚠️ 未复核 | `postgres:16-alpine` 已改经 `docker.m.daocloud.io` 拉取成功；k3d/Helm 路径已完整验证（上行），Compose 路径待按第 10 节命令执行并 `reconcile` 复核 |
| k3d + Helm 实际安装 | ✅ 已验证 | k3d 集群 `lab`（1 server + 3 agent，k3s v1.35.5）：Chart 0.2.0 `helm upgrade --install --wait` 成功（hook 迁移 Job 重试覆盖 PG 就绪窗口）；`/healthz` `/readyz` 200、seed、`scripts/smoke_cluster.sh` 9 步冒烟、`reconcile` 退出码 0 全通过；排障演练（Pod 删除重建/扩缩容/ErrImagePull+rollout undo）完成；证据见 `docs/evidence.md` |
| Terraform 模块 | ✅ 已验证 | `deploy/terraform`（modules/billing + observability，envs/local-k3d）：实测接管手动 release（`terraform state list` 含 helm_release + KafkaTopic）、**二次 apply 0 变更**、PVC 数据连续（seed 幂等）；chart 0.2.2 全量开关（consumer/HPA/PDB/netpol/monitoring/cronJobs）经 values 透传上线；踩坑实录见 `docs/evidence.md` |

---

## 11. 项目结构

```text
jifei_project/             # 仓库根
├── app/
│   ├── main.py              # FastAPI 入口、异常处理、请求日志、静态面板挂载
│   ├── config.py            # pydantic-settings 配置
│   ├── database.py          # engine / Session / 事务辅助（SQLite BEGIN IMMEDIATE）
│   ├── models.py            # SQLAlchemy 模型与唯一约束
│   ├── schemas.py           # 请求校验（Decimal、计量、批次）
│   ├── serializers.py       # 响应序列化（nano/USD 双格式）
│   ├── money.py / timeutil.py / errors.py / constants.py
│   ├── seed_data.py         # 默认价目表
│   ├── cli.py               # init-db / seed / create-tenant / new-key / reconcile / serve ...
│   ├── mock_gateway.py      # Mock OpenAI 兼容网关
│   ├── services/            # pricing / wallet / accounts / billing / reconciliation
│   ├── routers/             # admin.py / tenant.py / health.py
│   └── static/index.html    # 原生 HTML 控制台
├── alembic/ + alembic.ini   # 数据库迁移
├── integrations/litellm/    # LiteLLM 回调 + spool 重放 CLI
├── scripts/                 # demo_flow.py / mock_gateway.py
├── tests/                   # pytest 测试套件
├── deploy/helm/billing/     # Helm Chart
├── docs/                    # architecture / api / operations / iac
├── Dockerfile / docker-compose.yml / Makefile / requirements.txt
└── 计费系统.md              # 原始需求
```

## 12. 已知边界与下一步

- 本仓库定位为**计费控制面与本地可维护实现**：不包含真实 vLLM 推理集群、限流网关、Prometheus/Grafana 与 Terraform 云资源；Mock 网关只用于验证预授权/捕获链路，token 估算为 `len/4` 近似。
- 过期预授权采用惰性释放 + 维护接口/CLI 批量释放，未内置后台调度线程；生产可接 CronJob 定时执行 `expire-reservations`。
- 用量事件与账单查询按单租户索引设计；超大规模可增加按月分区与汇总表。
- 下一步：LiteLLM Proxy 真实接入 + RPM/TPM 限流、Prometheus 指标导出、Locust 压测与 SLO 报告、Kind + Terraform 环境交付、推理服务灰度迁移/双写校验/回滚演练（见 `docs/iac.md`）。
