# API 参考

基础地址默认 `http://127.0.0.1:8000`；完整实时契约以运行中服务的 `/openapi.json` 与 `/docs` 为准。

## 1. 认证与通用约定

| 调用方 | 认证方式 | 说明 |
|---|---|---|
| 管理端 `/admin/v1/*` | `X-Admin-Token: <BILLING_ADMIN_TOKEN>` 或 `Authorization: Bearer <admin token>` | 缺失/错误返回 401 `invalid_admin_token` |
| 租户端 `/v1/*` | `Authorization: Bearer sk_bill_...` | 无效/吊销 401 `invalid_api_key`；租户暂停 403 `tenant_suspended` |
| 健康检查与面板 | 无 | `/healthz`、`/readyz`、`/`、`/docs`、`/openapi.json` |

通用响应头：`X-Request-ID` 每个响应都会返回（可由请求头传入或服务端生成）。

错误体统一：

```json
{"error": {"code": "insufficient_funds", "message": "Insufficient available balance", "details": {"available_nano": 3000000000, "required_nano": 3500000000, "available_usd": "3.00", "required_usd": "3.50"}}}
```

金额字段命名：`*_nano` 为整数 nano-USD，`*_usd` 为十进制字符串（最多 9 位小数）。分页返回 `{"items": [...], "count": n}`；列表参数通常为 `limit`（1–200，默认 50）与 `offset`（≥0）。

### 常见错误码

| HTTP | error.code | 触发场景 |
|---:|---|---|
| 400 | `invalid_idempotency_key` / `invalid_request_key` / `invalid_idempotency_key` | 幂等键为空或超长 |
| 401 | `invalid_admin_token` / `invalid_api_key` | 认证失败 |
| 402 | `insufficient_funds` | 预授权可用额度不足；`details` 含 `available_nano`、`required_nano` 等 |
| 403 | `tenant_suspended` | 租户状态为 `suspended` |
| 404 | `tenant_not_found` / `api_key_not_found` / `reservation_not_found` / `alert_not_found` | 资源不存在或不属于当前租户 |
| 409 | `slug_taken` / `idempotency_key_conflict` / `adjustment_exceeds_credit_limit` / `price_book_not_draft` / `reservation_already_captured` / `reservation_released` | 唯一性/状态冲突 |
| 422 | `validation_error` / `model_not_priced` / `meter_not_priced` / `no_active_meter` / `invalid_time_range` | 请求校验失败或计价失败 |
| 503 | `no_active_price_book` | 尚无 active 价目表 |

> 具体错误码字符串以 `app/errors.py` 和 `app/services/*.py` 为准；`model_mismatch` 作为用量事件上的 `error` 字段落库，不直接作为 HTTP 错误返回。

## 2. 管理端 API

### 2.1 租户

**`POST /admin/v1/tenants`** — 创建租户、钱包，默认同时签发一个 API Key。201。

```json
{
  "name": "Acme AI",
  "slug": "acme",
  "create_key": true,
  "key_name": "default",
  "credit_limit_usd": "0",
  "low_balance_threshold_usd": "5.00"
}
```

- `slug` 可选（2–64，`a-z0-9-`），不传由名称生成并自动去重；显式重复返回 409 `slug_taken`。
- `low_balance_threshold_usd` 省略时使用 `BILLING_LOW_BALANCE_DEFAULT_USD`；显式 `null` 表示关闭。

响应（201）：

```json
{
  "tenant": {"id": "ten_...", "name": "Acme AI", "slug": "acme", "status": "active", "created_at": "...", "wallet": {"balance_nano": 0, "frozen_nano": 0, "credit_limit_nano": 0, "available_nano": 0, "balance_usd": "0", "...": "..."}},
  "api_key": {"id": "key_...", "tenant_id": "ten_...", "name": "default", "key_prefix": "sk_bill_xxxxxxxx", "active": true, "created_at": "...", "revoked_at": null},
  "raw_api_key": "sk_bill_..."
}
```

`raw_api_key` **只在创建/新签 Key 时返回一次**；后续列表只含 `key_prefix`。

**`GET /admin/v1/tenants`** — 返回 `{"items": [租户(含 wallet)], "count": n}`。

**`GET /admin/v1/tenants/{tenant_id}`** — 返回租户对象（含 `wallet`）；不存在 404。

**`PATCH /admin/v1/tenants/{tenant_id}`** — 可更新 `name`、`status`（`active|suspended`）、`credit_limit_usd`、`low_balance_threshold_usd`（传 `null` 关闭低余额告警；`0` 同样禁用阈值触发）。响应为更新后的租户对象。

### 2.2 API Key

| 接口 | 说明 |
|---|---|
| `POST /admin/v1/tenants/{tenant_id}/keys` `{"name":"ci-key"}` | 201，返回 `{"api_key": {...}, "raw_api_key": "sk_bill_..."}` |
| `GET /admin/v1/tenants/{tenant_id}/keys` | `{"items": [不含明文/哈希的 Key 信息], "count": n}` |
| `DELETE /admin/v1/tenants/{tenant_id}/keys/{key_id}` | 吊销（幂等，返回 `active=false`、`revoked_at`）；`key_id` 必须属于该租户 |

### 2.3 钱包与充值/调账

**`POST /admin/v1/tenants/{tenant_id}/wallet/recharge`** — 充值（金额 > 0，≤ 9 位小数）。支持请求头 `Idempotency-Key`（≤100 字符）。

```json
{"amount_usd": "50.00", "description": "initial credit"}
```

响应 200：

```json
{
  "ledger_entry": {"id": "led_...", "entry_type": "topup", "amount_nano": 50000000000, "amount_usd": "50.00", "balance_after_nano": 50000000000, "balance_after_usd": "50.00", "idempotency_key": "topup:ten_...:topup-001", "...": "..."},
  "wallet": {"tenant_id": "ten_...", "balance_nano": 50000000000, "balance_usd": "50.00", "frozen_nano": 0, "credit_limit_nano": 0, "available_nano": 50000000000, "available_usd": "50.00", "low_balance_threshold_nano": 5000000000, "low_balance_threshold_usd": "5.00", "...": "..."},
  "idempotent_replay": false
}
```

- 同 `Idempotency-Key` 同金额再次请求：200，返回原 `ledger_entry`，`idempotent_replay=true`，不重复入账。
- 同 key 不同金额：409 `idempotency_key_conflict`。
- 未带幂等键的每次请求都是独立入账。

**`POST /admin/v1/tenants/{tenant_id}/wallet/adjust`** — 调账（运维补偿/扣减），`amount_usd` 可正可负但不能为 0。负向调整不得使余额低于 `-credit_limit_nano`，否则 409 `adjustment_exceeds_credit_limit`。支持 `Idempotency-Key`，响应结构同上（`entry_type="adjustment"`）。

**`GET /admin/v1/tenants/{tenant_id}/wallet`** — 钱包对象。

**`GET /admin/v1/tenants/{tenant_id}/ledger`** — 账本流水，倒序。查询参数：`entry_type`（`topup|adjustment|usage`）、`limit`、`offset`。返回 `{"items":[ledger_entry...], "count": n}`。

### 2.4 价目表

**`POST /admin/v1/price-books`** — 新建 `draft` 价目表，版本号自动递增，201。

```json
{
  "name": "2026 Q1 price book",
  "note": "gpt-4o price increase",
  "items": [
    {"model": "gpt-4o-mini", "meter": "input_tokens", "unit_quantity": 1000000, "price_usd": "0.15"},
    {"model": "gpt-4o-mini", "meter": "output_tokens", "unit_quantity": 1000000, "price_usd": "0.60"},
    {"model": "llama-3.1-70b-gpu", "meter": "gpu_seconds", "unit_quantity": 3600, "price_usd": "0.50"}
  ]
}
```

- `meter` 仅允许 `input_tokens`、`output_tokens`、`gpu_seconds`；`unit_quantity` > 0；`price_usd` ≥ 0，最多 9 位小数。
- 同价目表内 `(model, meter)` 不得重复；`items` 至少 1 条、最多 2000 条；违反返回 422 `validation_error`。
- 响应为完整价目表对象：`{"id","version","name","note","status","created_at","activated_at","items":[{"id","model","meter","unit_quantity","unit_price_nano","price_usd"}]}`。

| 接口 | 说明 |
|---|---|
| `GET /admin/v1/price-books` | 全部版本列表（按版本倒序）`{"items":[...], "count": n}` |
| `GET /admin/v1/price-books/active` | 当前 active 版本（无则 404/503 以实际实现为准） |
| `GET /admin/v1/price-books/{id}` | 指定版本详情 |
| `POST /admin/v1/price-books/{id}/activate` | 激活：当前 active 归档，该版本设为 active；重复激活已 active 幂等 200；已归档 409 `price_book_not_draft` |

### 2.5 告警、总览、对账与维护

- **`GET /admin/v1/alerts`**：查询参数 `status=open|resolved`、`tenant_id`、`type`、`limit`、`offset`。返回 `{"items":[alert...], "count": n}`。
- **`POST /admin/v1/alerts/{alert_id}/resolve`**：管理员手动恢复；已恢复的重复调用保持幂等 200。
- **`GET /admin/v1/tenants/{tenant_id}/alerts`**：单租户告警，支持 `status`、`type` 过滤。
- **`GET /admin/v1/tenants/{tenant_id}/usage`**、`/ledger`、`/reservations`、`/statement`：与租户端相同语义，管理员可跨租户查看。
- **`GET /admin/v1/overview`**：控制台总览 `{"totals":{"tenants","active_tenants","balance_nano","frozen_nano","available_nano","open_alerts",...}, "usage_24h":{...}, "active_price_book":{...}, "tenants":[...], "recent_usage":[...], "recent_alerts":[...], "checked_at":"..."}`；读取前会释放过期预授权。
- **`GET /admin/v1/reconciliation`**：查询参数 `tenant_id`（可选）。返回：

  ```json
  {
    "ok": true, "checked_at": "...", "tenants_checked": 1,
    "issues": [], "warnings": [],
    "tenants": [{
      "tenant_id": "ten_...", "tenant_slug": "acme", "ok": true,
      "balance_nano": 0, "ledger_sum_nano": 0, "ledger_entries": 0,
      "frozen_nano": 0, "held_reservations_amount_nano": 0, "held_reservations": 0,
      "billed_usage_nano": 0
    }]
  }
  ```

  `issues` 元素形如 `{"code":"balance_mismatch","tenant_id":"...","diff_nano":123,"actual_nano":...,"expected_nano":...,"message":"..."}`；`warnings` 例如 `overdraft`。存在 issue 时 `ok=false`（HTTP 仍 200）；指定不存在的 `tenant_id` 返回 404。
- **`POST /admin/v1/maintenance/expire-reservations`**：扫描全部租户并释放过期预授权，返回 200 `{"expired": n}`。

## 3. 租户端 API（`/v1`）

### 3.1 余额与价目表

**`GET /v1/billing/balance`** — 读取前惰性释放该租户过期预授权。返回：

```json
{
  "tenant_id": "ten_...", "currency": "USD",
  "balance_nano": 9999980000, "balance_usd": "9.99998",
  "frozen_nano": 0, "frozen_usd": "0",
  "credit_limit_nano": 0, "credit_limit_usd": "0",
  "available_nano": 9999980000, "available_usd": "9.99998",
  "low_balance_threshold_nano": 5000000000, "low_balance_threshold_usd": "5.00",
  "updated_at": "..."
}
```

**`GET /v1/billing/prices`** — 当前 active 价目表对象（同上价目表结构）。无 active 时 503 `no_active_price_book`。

### 3.2 预授权

**`POST /v1/billing/authorize`** — 可选请求头 `Idempotency-Key`（≤128 字符，非法 400 `invalid_request_key`）。

```json
{"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 100, "gpu_seconds": 0, "ttl_seconds": 600}
```

- 字段：`model` 必填；`input_tokens` 默认 0；`max_output_tokens` 省略时用默认 1024，显式 `0` 表示不预估输出；`gpu_seconds` 省略且模型定价 GPU 时用默认 60，否则 0；`ttl_seconds` 1–86400，省略用 `BILLING_RESERVATION_TTL_SECONDS`。
- 估算费用 = 按 active 价目表对上述输入、最大输出、GPU 秒分别向上取整求和。
- 成功 200：

  ```json
  {
    "reservation": {
      "id": "res_...", "tenant_id": "ten_...", "model": "gpt-4o-mini", "status": "held",
      "amount_nano": 210000, "amount_usd": "0.00021",
      "actual_amount_nano": null, "actual_amount_usd": null,
      "price_book_id": "pb_...", "price_book_version": 1,
      "request_key": "req-1", "estimated_input_tokens": 1000, "max_output_tokens": 100,
      "estimated_gpu_seconds": 0, "usage_event_id": null,
      "expires_at": "...", "created_at": "...", "updated_at": "..."
    },
    "wallet": {"balance_nano": 10000000000, "frozen_nano": 210000, "available_nano": 9999790000, "...": "..."},
    "idempotent_replay": false
  }
  ```

- 余额不足：402 `insufficient_funds`，先提交 `insufficient_funds` 告警再返回；响应 `error.details` 至少包含 `available_nano`、`required_nano`、`available_usd`、`required_usd`。
- 同 `Idempotency-Key` 同模型重放：200，返回同一预授权且 `idempotent_replay=true`，不重复冻结；同 key 不同模型 409 `idempotency_key_conflict`。
- 无 active 价目表：503 `no_active_price_book`；模型未定价：422 `model_not_priced`。

### 3.3 捕获与释放

**`POST /v1/billing/reservations/{reservation_id}/capture`**

```json
{"input_tokens": 1000, "output_tokens": 50, "gpu_seconds": 0, "event_id": "call-001", "occurred_at": "2026-12-19T04:00:00Z", "metadata": {"trace": "abc"}}
```

- 至少一项用量 > 0（否则 422）；所有用量非负。
- 按预授权的价目表版本计算实际费用，释放冻结并写 `usage` 账本分录；生成 `usage_events` 事件（`source="reservation"`，未传 `event_id` 时为 `capture:{reservation_id}`）。
- 成功 200：`{"reservation": {...status:"captured", actual_amount_nano:..., usage_event_id:...}, "usage": {...}, "wallet": {...}, "idempotent_replay": false}`。
- 幂等/冲突：已捕获且无 `event_id` 或 `event_id` 相同 → 200 `idempotent_replay=true` 返回原结果；已捕获且 `event_id` 不同 → 409 `reservation_already_captured`；已释放 → 409 `reservation_released`；不存在/不属于本租户 → 404 `reservation_not_found`。
- 计量未定价等错误会让本次捕获事务回滚（预授权保持 `held`），返回 422。

**`POST /v1/billing/reservations/{reservation_id}/release`** — 释放冻结并置 `released`，200 返回 `{"reservation": {...}, "wallet": {...}, "idempotent_replay": false}`；已释放/已过期再次调用返回 200 且 `idempotent_replay=true`。

**`GET /v1/billing/reservations`** — 查询参数 `status`、`limit`、`offset`，返回 `{"items":[reservation...], "count": n}`；读取前释放过期预授权。

**`GET /v1/billing/reservations/{reservation_id}`** — 返回单个预授权对象（不包裹在 `reservation` 字段中）；跨租户返回 404。

### 3.4 用量事件

**`POST /v1/usage/events`**

```json
{
  "events": [
    {"event_id": "call-001", "model": "gpt-4o-mini", "input_tokens": 1000, "output_tokens": 50},
    {"event_id": "call-002", "model": "llama-3.1-70b-gpu", "input_tokens": 900, "output_tokens": 260, "gpu_seconds": 42, "metadata": {"source": "batch"}},
    {"event_id": "call-003", "model": "gpt-4o-mini", "input_tokens": 10, "reservation_id": "res_..."}
  ]
}
```

- `events` 1–500 条；每条至少一项用量 > 0；`event_id` 1–128 字符、`model` 1–120 字符；支持 `occurred_at`（ISO8601，默认当前时间）与 `metadata`。
- 响应 200（即使部分事件 `rejected/failed`）：

  ```json
  {
    "results": [
      {"event": {"id": "uev_...", "event_id": "call-001", "status": "billed", "source": "api", "model": "gpt-4o-mini", "input_tokens": 1000, "output_tokens": 50, "gpu_seconds": 0, "amount_nano": 180000, "amount_usd": "0.00018", "price_book_id": "pb_...", "price_book_version": 1, "reservation_id": null, "ledger_entry_id": "led_...", "error": null, "occurred_at": "...", "processed_at": "...", "created_at": "...", "metadata": {}}, "duplicate": false}
    ],
    "summary": {"total": 1, "billed": 1, "duplicate": 0, "rejected": 0, "failed": 0}
  }
  ```

- 状态语义详见 README 4.5 与 `docs/architecture.md` 6.2：`billed`（成功扣费）、`duplicate=true`（已计费事件重复提交）、`rejected`（`error="insufficient_funds"`，可充值后同 `event_id` 重试）、`failed`（如 `model_not_priced`、`meter_not_priced`、`no_active_price_book`、`reservation_not_found`、`reservation_already_captured`、`reservation_released`、`model_mismatch`，修复后可重试）。
- 整批字段校验失败返回 422，整批不入账。

### 3.5 查询与账单

| 接口 | 查询参数 | 说明 |
|---|---|---|
| `GET /v1/billing/usage` | `model`、`status`、`limit`、`offset` | 本租户用量事件，倒序，`{"items":[usage_event...], "count": n}` |
| `GET /v1/billing/ledger` | `entry_type`、`limit`、`offset` | 本租户账本流水，倒序，`{"items":[ledger_entry...], "count": n}` |
| `GET /v1/billing/alerts` | `status`、`type`、`limit`、`offset` | 本租户告警，倒序；`alert` 结构见 2.5 |
| `GET /v1/billing/statement` | `start`、`end`（ISO8601，可选） | 账单汇总，见下 |

**账单汇总**（`start`/`end` 仅过滤用量事件的 `occurred_at`，默认近 30 天；`start > end` 返回 422 `invalid_time_range`）：

```json
{
  "tenant_id": "ten_...",
  "range": {"start": "...", "end": "..."},
  "wallet": {"balance_nano": 9999382166, "frozen_nano": 0, "available_nano": 9999382166, "balance_usd": "9.999382166", "...": "..."},
  "usage": {
    "events": 2, "total_nano": 6178334, "total_usd": "0.006178334",
    "by_model": [{"model": "llama-3.1-70b-gpu", "events": 1, "amount_nano": 6169334, "amount_usd": "0.006169334"}, "..."],
    "by_status": {"billed": 2, "rejected": 0, "failed": 0}
  },
  "ledger": {
    "entries": 3, "topup_nano": 10000000000, "adjustment_nano": 0, "usage_charge_nano": 6178334,
    "net_change_nano": 9993821666
  }
}
```

> 账本资金流按账本分录的 `created_at` 统计，不受 `start/end` 过滤；`usage` 聚合受时间范围过滤（以 `occurred_at` 为准）。实际字段以响应为准（`by_model` 按 `amount_nano` 倒序）。

## 4. 健康检查与面板

| 接口 | 响应 |
|---|---|
| `GET /healthz` | `{"status": "ok", "app": "...", "version": "..."}` |
| `GET /readyz` | 执行 `SELECT 1` 检查数据库；成功 `{"status": "ready", "database": "ok"}`，失败返回 503 |
| `GET /` | 原生 HTML 控制台 |
| `GET /docs` | Swagger UI |
