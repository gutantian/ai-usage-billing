# 云原生交付：Helm、Kind 与 IaC 路线

本文件把 `计费系统.md` 中 Terraform / Kubernetes / Helm / 迁移割接的方向落到当前仓库：
**Helm Chart 已提供**，可在本地 Kind/K3s 上部署计费服务 + 内置 PostgreSQL；Terraform 与推理服务灰度迁移作为下一阶段演进路线给出具体落点，避免在本地验证前堆叠未经验证的基础设施代码。

## 0. 当前验证状态

- 已验证：`helm lint deploy/helm/billing` 与 `helm template`（Helm v3.16.4，分别渲染默认内置 PG 与 `postgres.enabled=false` 外部库两种配置）；`docker build -t ai-usage-billing:0.1.0 .`；单容器 SQLite 冒烟（`/readyz`、`seed`、`/admin/v1/overview`）；`docker compose config`。
- 未在本机完成：`docker compose up`（拉取 `postgres:16-alpine` 超时）、Kind 集群内 `helm upgrade --install` 实际安装与 PostgreSQL 路径运行时验证。首次在联网环境执行请按下面步骤并保留 `kubectl get pods`、`/readyz`、`reconcile` 输出作为验收证据。

## 1. 本地 Docker Compose（已提供）

```powershell
docker build -t ai-usage-billing:0.1.0 .
docker compose up -d --build
docker compose exec billing python -m app.cli seed
# 浏览器打开 http://127.0.0.1:8000
```

- `postgres`：PostgreSQL 16 + 健康检查 + 命名卷 `pgdata`。
- `billing`：`postgresql+psycopg://...` 连接串，启动时执行 `python -m app.cli init-db`；`BILLING_ADMIN_TOKEN` 可用环境变量覆盖。
- `gateway`（`--profile gateway`）：Mock OpenAI 网关，`BILLING_BASE_URL=http://billing:8000`，映射 8001。

## 2. Helm Chart（`deploy/helm/billing`）

Chart 内容：

| 资源 | 说明 |
|---|---|
| `Deployment` | 计费服务；initContainer 执行 `python -m app.cli init-db`；主容器 `uvicorn app.main:app --proxy-headers`；`/healthz` 存活、`/readyz` 就绪；非 root（uid 10001）与只读安全上下文 |
| `Service` | ClusterIP，端口 8000 |
| `ConfigMap` | 非敏感配置（默认输出 token、GPU 估算秒数、低余额阈值、预授权 TTL） |
| `Secret` | `database-url` 与 `admin-token` |
| `StatefulSet` + headless `Service` | 可选的单实例 PostgreSQL 16（`postgres.enabled=true`，PVC 默认 1Gi）；生产建议关闭并设置 `config.databaseUrl` 指向托管库 |

关键 values：

| 值 | 默认 | 说明 |
|---|---|---|
| `image.repository` / `image.tag` | `ai-usage-billing` / `0.1.0` | 本地构建标签保持一致 |
| `adminToken` | `dev-admin-token-change-me` | 必须通过 `--set` 或外部 Secret 覆盖 |
| `config.databaseUrl` | 空 | 为空且 `postgres.enabled=true` 时使用内置 PostgreSQL |
| `postgres.enabled` | `true` | 生产建议 `false` + 外部数据库 |
| `postgres.password` | `billing` | 演示值，生产必须覆盖 |
| `replicaCount` | `1` | 多副本依赖 PostgreSQL；SQLite 不适合多副本 |

### 2.1 Kind 本地部署步骤

前置：Docker、kind、kubectl、helm。

```powershell
# 1) 构建镜像并加载到 Kind 集群
kind create cluster --name billing-lab
docker build -t ai-usage-billing:0.1.0 .
kind load docker-image ai-usage-billing:0.1.0 --name billing-lab

# 2) 安装 Chart（覆盖管理 Token 与 PG 密码）
helm upgrade --install billing deploy/helm/billing `
  --set adminToken="change-me-now" `
  --set postgres.password="change-me-db" `
  --wait --timeout 180s

# 3) 本地访问
kubectl port-forward svc/billing 8000:8000

# 4) 写入演示数据 / 运维命令
kubectl exec deploy/billing -- python -m app.cli seed
kubectl exec deploy/billing -- python -m app.cli reconcile
```

验证：`kubectl get pods` 全部 Ready；`GET http://127.0.0.1:8000/readyz` 返回 ready；打开控制台并完成一笔充值/用量事件。

清理：`helm uninstall billing`，若需要同时删除 PVC：`kubectl delete pvc -l app.kubernetes.io/instance=billing`，最后 `kind delete cluster --name billing-lab`。

### 2.2 生产化注意事项

- 使用外部 PostgreSQL（RDS/Cloud SQL/自建高可用）并配置备份；Chart 内置 PG 仅用于本地演示。
- 迁移从 initContainer 改为发布流水线中的独立 Job（避免多副本并发执行 Alembic）；或保持 `replicaCount=1` 先验证。
- `adminToken`、数据库密码放入 External Secrets/Vault，不写入 values 文件。
- 增加 `NetworkPolicy`（仅网关与运维入口可访问计费服务）、`PodDisruptionBudget`、`HorizontalPodAutoscaler`（需 PostgreSQL 且压测确定容量拐点）。
- 接入 Prometheus 指标与日志采集（stdout JSON/文本日志、`X-Request-ID` 贯穿网关到计费）。

## 3. Terraform 路线（下一阶段）

当前仓库不包含可直接 apply 的 Terraform 模块，避免提交未经 `terraform plan` 验证的云资源代码。建议按以下结构演进并在 Kind/本地先验证：

```text
deploy/terraform/
├── modules/
│   ├── network/          # VPC/子网/安全组（或复用现有 VPC 数据源）
│   ├── kubernetes/       # 托管 K8s 或 kind 集群（terraform-provider-kind / k3d）
│   ├── database/         # 托管 PostgreSQL、参数组、备份策略
│   ├── registry/         # 镜像仓库与最小权限拉取凭证
│   └── observability/    # Prometheus/Grafana/告警规则（kube-prometheus-stack）
└── envs/
    ├── dev/              # 本地/开发：小规格、单副本、内置 PG 可选
    └── staging/          # 预发：外部 PG、多副本、备份 + 告警
```

实施顺序：

1. **State 与 provider 基线**：远程 state（S3/Terraform Cloud 等）+ 锁；`terraform fmt` / `validate` / `plan` 进入 CI；敏感变量不入库。
2. **Kubernetes 命名空间与 Helm Release**：用 `helm_release` 部署 `deploy/helm/billing`（values 按 env 拆分），管理 Token/DB 密码由 Secret 管理组件注入。
3. **数据库模块**：托管 PostgreSQL、自动备份、最小权限账号；输出连接串写入 Secret。
4. **可观测模块**：kube-prometheus-stack + 针对 `/readyz`、5xx、402/409/503、对账失败的告警规则。
5. **变更流程**：`terraform plan` 评审 → 备份 → apply → `helm test`/冒烟脚本 → 回滚预案；对应 `计费系统.md` 中的“变更计划、审批、回滚流程”。

## 4. CI/CD 与验收流水线建议

```yaml
# 伪代码：GitHub Actions / GitLab CI 阶段
stages:
  - lint:       ruff/flake8 + mypy（可选）+ helm lint deploy/helm/billing
  - test:       uv sync --dev --extra postgres && uv run pytest --cov=app --cov-report=term-missing
  - demo:       uv run python scripts/demo_flow.py          # 端到端冒烟
  - build:      docker build -t $REGISTRY/ai-usage-billing:$GIT_SHA .
  - iac:        terraform fmt -check && terraform validate && terraform plan
  - deploy:     helm upgrade --install --atomic --wait       # 预发/生产按环境
  - smoke:      curl /readyz → seed 或只读校验 → reconcile 退出码 0
```

验收证据建议留档：pytest 报告/覆盖率、`demo_flow.py` 输出、`docker compose` 启动与对账结果、Kind 部署截图、故障演练记录。

## 5. 推理服务灰度迁移与割接演练（对齐 `计费系统.md` 主线）

计费服务已为割接提供稳定的用量入口（`/v1/usage/events` 幂等 + 预留捕获）和校验工具（对账、账单汇总）。下一阶段可在 `mock_gateway.py` / LiteLLM 之上扩展：

1. **双写校验**：迁移期间网关同时调用旧计费链路与新计费服务（使用同一个 `event_id`），对比两边金额/余额；新链路失败进入 spool，不阻断旧链路。
2. **流量切分**：按租户/百分比把网关请求切到新集群；用 Locust 压测对比迁移前后成功率、P50/P99、TTFT/计费延迟。
3. **前置校验脚本**：迁移前核对旧库余额/账本与对账结果；导出快照并转换为新系统充值 + 余额调整分录（所有导入操作带幂等键与审计说明）。
4. **切换与回滚**：路由权重 0→10%→50%→100%，每步观察对账 `ok`、402/409/503 与告警；异常时把权重切回旧链路，新链路事件保留幂等重放能力，避免丢计量。
5. **报告输出**：接口一致性差异表、延迟/成功率对比、问题与回滚耗时，作为迁移演练证据。
