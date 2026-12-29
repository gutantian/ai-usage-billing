# 更新日志（Changelog）

本项目的所有显著变更均记录在本文件中。
格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [0.1.1] - 2026-12-29

运维与可观测性版本：K8s 生产化、IaC 接管、CI 门禁、指标暴露。

### Added

- **Prometheus 指标**：`/metrics`（prometheus-fastapi-instrumentator），自定义 `billing_usage_events_total` / `billing_reservations_total` 计数器（services 层 11 个插入点，零业务逻辑改动）。
- **Kafka 用量消费链路**：`app/usage_consumer.py`（poll 攒批 → 幂等转发 `/v1/usage/events` → 成功后提交偏移，SIGTERM 优雅退出）+ `scripts/kafka_produce_usage.py` 生产工具 + 33 个纯逻辑单测。
- **Helm Chart 0.2.0 生产化**：迁移改 pre-install/pre-upgrade hook Job（多副本安全）、内置 PG 挂 pre-hook 防死锁、HPA / PDB / NetworkPolicy / consumer Deployment / ServiceMonitor / PrometheusRule（7 条告警）/ 定时任务（过期释放 + 对账）模板，全部 feature-flag 默认关闭。
- **Terraform 模块**（`deploy/terraform`）：`modules/billing`（helm_release + KafkaTopic 纳管）、`modules/observability`（kube-prometheus-stack）、`envs/local-k3d` 环境层；实测接管手动 release，二次 apply 0 变更。
- **CI/CD**（`.github/workflows/ci.yml`）：lint（ruff/helm/terraform）→ test（覆盖率门禁 80%）→ demo → **kind 集群安装 + 九步冒烟** → build（GHCR）→ security（trivy/pip-audit）；Dependabot 三组依赖巡检；发布与回滚 SOP（`docs/release.md`）。
- **监控资产**（`deploy/monitoring`）：Grafana 计费总览面板（7 面板）、Alertmanager 分级收敛路由；`docs/monitoring.md` 告警处置手册（7 条告警 × 值班动作 + 消费 lag 排查 SOP）。
- **压测脚本**：`scripts/loadtest/locustfile.py`（预授权/捕获 : 批量事件 = 3:1，自动建租户充值）。
- **证据归档**：`docs/evidence.md`（k3d 真实部署、9 步冒烟、排障演练、Terraform 幂等接管）。

### Changed

- ruff 基线清零（`ruff.toml`：E4/E7/E9/F，line-length 100）；Makefile `lock` 导出含 `--extra kafka`。

## [0.1.0] - 2026-12-29

首个可用版本：本地可维护的多租户 AI 用量计费系统（Token / GPU 秒双计量）。

### Added

- **多租户计费核心**：租户 / API Key / 钱包 / 账本模型，充值与余额快照，低余额自动熔断（HTTP 402），管理面走 `X-Admin-Token` 鉴权。
- **预授权-捕获两段式计费**：`/v1/billing/authorize` 冻结估算金额，捕获按实际用量结算，支持取消、TTL 过期释放与 `Idempotency-Key` 幂等重试。
- **Token 与 GPU 秒双计量**：默认价目表（`app.cli seed` 一键写入，幂等），`/v1/usage/events` 批量上报、重复 `event_id` 幂等丢弃。
- **对账接口**：`/admin/v1/reconciliation` 校验余额=账本、冻结=未决预授权、账单金额与用量一致，不一致即返回 `ok=false` 明细。
- **LiteLLM 集成**（`integrations/litellm`）：模型网关侧接入计费（预授权 + 用量回传），不侵入业务代码。
- **部署链路**：Dockerfile（含迁移自举）、Helm Chart `deploy/helm/billing`（可选内置 PostgreSQL 16，Helm v3 兼容）、`scripts/smoke_cluster.sh` 九步集群冒烟与 `scripts/demo_flow.py` 本地端到端演示。
- **质量基线**：59 项 pytest 测试（覆盖率约 85%），覆盖并发、幂等、对账与运维接口。
