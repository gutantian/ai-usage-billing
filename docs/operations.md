# 运维手册（Runbook）

## 1. 启动与健康检查

```powershell
uv sync --dev --extra postgres
uv run python -m app.cli init-db
uv run python -m app.cli seed            # 仅演示/首次；生产不要执行
uv run python -m app.cli serve --host 0.0.0.0 --port 8000
```

- `GET /healthz`：进程存活（不访问数据库）。
- `GET /readyz`：执行 `SELECT 1`，数据库不可用返回 503。K8s/Compose 用 `/readyz` 做就绪探针。
- 请求日志包含方法、路径、状态码、耗时毫秒与 `X-Request-ID`，排查时先取响应头中的 `rid`。
- 默认数据库 `data/billing.db`（SQLite）；`data/` 与 `.env` 已被 `.gitignore`/`.dockerignore` 排除。

## 2. 定时任务建议

当前过期预授权在访问钱包/预授权/对账/总览时**惰性释放**，另有批量接口与 CLI。生产建议每 1–5 分钟执行：

```powershell
uv run python -m app.cli expire-reservations
# 或轻量 HTTP（不读数据库连接以外的资源）
curl -s -X POST http://127.0.0.1:8000/admin/v1/maintenance/expire-reservations -H "X-Admin-Token: $ADMIN"
```

Linux cron 示例：

```cron
*/2 * * * * cd /opt/billing && /opt/billing/.venv/bin/python -m app.cli expire-reservations >> /var/log/billing-expire.log 2>&1
*/10 * * * * cd /opt/billing && /opt/billing/.venv/bin/python -m app.cli reconcile >> /var/log/billing-reconcile.log 2>&1
```

> 对账 CLI 存在 issue 时退出码为 1，可直接接入告警系统。调度作业不要与 `seed` 混用。

## 3. 对账与故障定位

```powershell
uv run python -m app.cli reconcile                  # 所有租户；异常退出码 1
uv run python -m app.cli reconcile --slug demo
curl -s "http://127.0.0.1:8000/admin/v1/reconciliation?tenant_id=ten_xxx" -H "X-Admin-Token: $ADMIN"
```

| `issues[].code` | 含义 | 排查与处置 |
|---|---|---|
| `balance_mismatch` | `wallets.balance_nano != SUM(ledger_entries.amount_nano)` | 应用逻辑应保证两者一致；先查是否有绕过账本直接改钱包的脚本/人工 SQL。用账本重算 `balance_after_nano` 链定位首次偏差。生产修复需审批：停止写入 → 备份 → 按账本重算钱包余额（或补一笔带说明与工单号的 `adjustment`）。 |
| `frozen_mismatch` | `wallets.frozen_nano != SUM(held reservations.amount_nano)` | 检查是否有异常中断的预授权或直接改库；先执行 `expire-reservations` 再核对；必要时对比 `reservations` 与钱包 `frozen_nano` 手工修复并记录工单。 |
| `usage_amount_mismatch` | 已 `billed` 的 `usage_events.amount_nano` 与账本 `usage` 分录金额不一致 | 检查是否人工改过用量表或账本；以价目表快照重算应有金额作为参考，禁止直接改账本，按差额调账并留痕。 |
| `warnings[].code = overdraft` | 钱包余额低于 `-credit_limit_nano`（对账 `ok` 仍可为 true） | 这是允许的业务状态（例如预授权过期后才捕获）。通知租户充值；若长期不还，可 `PATCH /admin/v1/tenants/{id}` `{"status":"suspended"}` 暂停服务。 |

**禁止**为了消除对账告警直接 `UPDATE wallets SET balance_nano=...`；所有资金修复优先通过 `POST /admin/v1/tenants/{id}/wallet/adjust`（带说明与幂等键）完成并审计。

## 4. 告警处置

| 告警类型 | 触发条件 | 自动恢复条件 | 值班动作 |
|---|---|---|---|
| `low_balance` | 阈值 `>0` 且 `available_nano ≤ threshold_nano` | 可用额度回升到阈值以上、阈值改为 `null/0`、或人工 resolve | 通知租户充值；确认是否为预期低余额 |
| `insufficient_funds` | 预授权 402 或用量事件 `rejected` | `available_nano ≥ metadata.required_nano`、或人工 resolve | 查看租户是否在调用中被拦截；充值后让调用方用**相同 `event_id`** 重试 `rejected` 事件；预授权需调用方重新发起 |
| `overdraft` | `balance_nano < -credit_limit_nano`（信用额度为 0 时即余额为负） | 充值/调账后余额回到信用额度内、或人工 resolve | 核对是否由过期预授权捕获或实际用量超出冻结导致；联系租户回款，必要时暂停租户 |

查询与恢复：

```bash
curl -s "$BASE/admin/v1/alerts?status=open" -H "X-Admin-Token: $ADMIN"
curl -s -X POST "$BASE/admin/v1/alerts/$ALERT_ID/resolve" -H "X-Admin-Token: $ADMIN"
# 调整阈值（null 关闭低余额阈值触发）
curl -s -X PATCH "$BASE/admin/v1/tenants/$TENANT_ID" -H "X-Admin-Token: $ADMIN" \
  -H "Content-Type: application/json" -d '{"low_balance_threshold_usd": null}'
```

## 5. 租户与 API Key 运维

- 新建租户并首充：`POST /admin/v1/tenants` → `POST /admin/v1/tenants/{id}/wallet/recharge`（带 `Idempotency-Key`），或 `uv run python -m app.cli create-tenant --name ... --recharge 50`。
- 签发新 Key（零停机轮换）：`POST /admin/v1/tenants/{id}/keys` 或 `python -m app.cli new-key --slug ... --name rollover-2026q1`；更新调用方配置并验证成功后，再 `DELETE` 旧 Key。
- 暂停/恢复租户：`PATCH /admin/v1/tenants/{id}` `{"status":"suspended"}` / `{"status":"active"}`；暂停后所有租户 API 返回 403 `tenant_suspended`，数据保留。
- 明文 Key 仅在签发时返回一次且不可找回；丢失只能重签并吊销旧 Key。

## 6. 备份与恢复

### 6.1 SQLite

- 在线备份使用 SQLite 备份 API，避免直接复制 WAL 中的不一致文件：

  ```powershell
  uv run python -c "import sqlite3; src=sqlite3.connect('data/billing.db'); dst=sqlite3.connect('data/billing-backup.db'); src.backup(dst); dst.close(); src.close()"
  ```

- 或停服后复制 `data/billing.db`（及残留的 `-wal`/`-shm`）。
- 恢复：停服 → 备份当前坏库 → 用备份文件替换 `data/billing.db` → 启动 → `python -m app.cli reconcile` 验证。

### 6.2 PostgreSQL

```bash
pg_dump -Fc -h <host> -U billing -d billing -f billing-$(date +%F).dump
pg_restore --clean --if-exists -h <host> -U billing -d billing billing-YYYY-MM-DD.dump
```

### 6.3 迁移前备份

执行 Alembic 升级或镜像升级前必须备份，并确认当前版本：`uv run alembic current`。

## 7. 数据库迁移与回滚

```powershell
uv run alembic current
uv run alembic upgrade head          # 等价于 python -m app.cli init-db
uv run alembic downgrade -1          # 回滚一个版本（先备份！）
```

- 容器启动命令与 Helm initContainer 都会执行 `python -m app.cli init-db`（幂等 `upgrade head`）。
- 多副本同时启动时迁移可能并发执行；生产推荐把迁移拆为发布流水线中的独立 Job/步骤，再滚动应用。
- 初始迁移文件：`alembic/versions/2f4f0c432f68_initial_schema.py`。

## 8. 故障演练与验证清单

以下演练均有自动化测试或脚本支持，可用于验收/面试展示：

| 演练 | 操作 | 预期 |
|---|---|---|
| 余额耗尽拦截 | 余额不足时调用预授权（见 `tests/test_wallet.py::test_insufficient_funds_gate_and_credit_limit`） | 402，`insufficient_funds` 告警持久化，重复拦截去重并保留最大 `required_nano`；充值后自动恢复，可成功预授权 |
| 直接事件欠费与补扣 | 入账时余额不足 → 标记 `rejected`；充值后同 `event_id` 重试（`test_usage_events.py`） | 重试复用原事件行并 `billed`，只扣一次；再次提交 `duplicate=true` |
| 价目表调价不追溯 | 旧价目表下预授权 → 激活新版本 → 捕获旧预授权 | 旧预授权按冻结时版本计价，新事件按新版本计价 |
| 预授权过期后捕获 | `ttl_seconds=1`，过期后捕获或携带 `reservation_id` 上报事件 | 按原价目表结算，允许透支并触发 `overdraft`，对账无硬性 issue |
| 计费服务短暂不可用 | LiteLLM 回调连接失败（`test_callback_spools_on_network_failure_and_replays` 或断开计费服务） | 事件写入本地 spool，推理调用不被阻断；服务恢复后 `python -m integrations.litellm.replay_spool` 幂等补扣 |
| 网关上游失败 | Mock 网关带 `X-Mock-Fail: 1` | 返回 503 `upstream_failure`，预授权被释放，不扣费 |
| 并发扣费一致性 | `uv run pytest tests/test_concurrency.py` | 8 线程不同事件全部成功且金额精确；8 线程相同 `event_id` 只扣一次 |
| 篡改检测 | 直接改钱包/用量金额后调用对账（`test_reconciliation_and_ops.py`） | 返回 `ok=false` 与 `balance_mismatch` / `frozen_mismatch` / `usage_amount_mismatch` 及差额 |
| 越权访问 | B 租户访问 A 预授权/捕获/释放/事件引用（`test_health_and_auth.py`） | 404 或 `failed` 事件，A 余额与冻结不受影响 |
| 服务重启恢复 | 重启计费服务/网关后查询余额与对账 | SQLite/PG 持久化数据完整，`reconcile` 通过；客户端用原 `event_id` / `Idempotency-Key` 重试不会重复扣费 |
| 压测/容量评估（下一步） | 使用 Locust 压 `/v1/usage/events` 与 `/v1/billing/authorize` | 观察延迟拐点与 SQLite/PostgreSQL 写锁竞争；目前可用并发 pytest 作为功能基线 |

## 9. 日志、监控与容量建议

- 现有：结构化访问日志（stdout）、`X-Request-ID`、`/healthz`、`/readyz`、`/admin/v1/overview`、对账 CLI/接口。
- 建议接入 Prometheus：请求量/延迟直方图、402/409/503 计数、预授权冻结额、各告警类型 open 数、对账 `ok` 指标、SQLite busy / PG 锁等待。
- 容量：SQLite 适合单实例本地/演示；多副本必须切换 PostgreSQL（Helm Chart 默认内置 PG，生产建议外部托管 PG 并设置备份）。
- 写热点：单租户高频扣费会串行化到钱包行锁；超大规模可考虑按租户分片或账本异步批处理，但需重新评估实时余额语义。
