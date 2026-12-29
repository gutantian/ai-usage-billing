# 更新日志（Changelog）

本项目的所有显著变更均记录在本文件中。
格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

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
