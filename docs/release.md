# 发布与回滚 SOP

> 适用范围：`gutantian/ai-usage-billing` 的正式发布、部署验证与故障回滚。
> 镜像仓库：`ghcr.io/gutantian/ai-usage-billing`。

## 1. 合入门禁

- PR 必须 **CI 全绿**（lint / test / demo / kind-smoke，push 到 main 时另有 build 推镜像）。
- PR 必须 **至少 1 个 approve** 后方可 merge。
- 分支保护（要求 CI 通过 + approve + 只允许 merge 到 main）由主线在 GitHub 仓库设置中开启，本文件不代替该配置。
- 涉及计费逻辑（授权 / 捕获 / 用量 / 对账）的 PR，按 PR 模板要求附对账验证说明。

## 2. 发布流程

1. **合并**：PR 满足门禁后 merge 到 `main`。
2. **构建**：CI `build` job 自动执行——`docker/build-push-action` 构建镜像并推送：
   - `ghcr.io/gutantian/ai-usage-billing:sha-<commit sha>`（精确版本，回滚锚点）
   - `ghcr.io/gutantian/ai-usage-billing:latest`（最新指针）
3. **部署**（**本地主动执行**，见第 4 节 CD 定位）：
   - Terraform 路径（`deploy/terraform` 就绪后）：本地 `terraform apply`，`image.tag` 指向本次 `sha-<sha>`。
   - 纯 Helm 路径：`helm upgrade --install billing deploy/helm/billing -n billing --create-namespace \
     --set image.repository=ghcr.io/gutantian/ai-usage-billing \
     --set image.tag=sha-<sha> \
     --set adminToken=<管理员Token> \
     --set postgres.password=<数据库密码> --wait`
4. **初始化与冒烟**：部署完成后执行 `kubectl -n billing exec deploy/billing -- python -m app.cli seed` 写入默认价目表（**必须先于用量上报，否则用量事件会 failed**），随后 port-forward 并跑冒烟：
   ```bash
   kubectl -n billing port-forward svc/billing 8000:8000 &
   BASE_URL=http://127.0.0.1:8000 ADMIN_TOKEN=<管理员Token> bash scripts/smoke_cluster.sh
   ```
   九步全过（healthz / readyz / 建租户 / 充值 / 预授权 / 捕获 / GPU 用量 / 对账 / 余额）才算部署验证成功。
5. **对账**：冒烟内置对账步骤；正式流量上线后定期（建议每日）调用 `/admin/v1/reconciliation` 全量对账，异常立即按第 3 节回滚并保留现场。
6. **登记**：版本号确认后，把 `CHANGELOG.md` 的 Unreleased 段落转为版本段并写日期；如有部署验证，同步更新 `docs/evidence.md`。

## 3. 回滚

两条路径，按故障类型取舍：

| 路径 | 命令 | 适用 | 取舍 |
| --- | --- | --- | --- |
| **A. Helm 回滚** | `helm rollback billing -n billing [--revision N]`（不指定则回退上一 revision） | Helm 部署、应用层故障（新版本代码/配置问题） | 最快（秒级，直接切回上一个 revision 的镜像与 values），**首选**；注意 revision 历史有限（默认 10），过老的版本需走路径 B |
| **B. Terraform 回退** | 把 `image.tag` 改回上一个 `sha-<旧sha>`，再 `terraform apply` | Terraform 管理的部署、需要回退超过 Helm revision 历史、或基础设施参数同时变更 | 状态收敛、可回退任意历史版本；但要走完整 apply 周期，较慢 |

回滚后：

- 重新执行第 2 节第 4 步（seed 幂等，可安全重复执行）与冒烟确认。
- 数据库迁移**只前进不回滚**（Alembic 迁移设计为向后兼容），旧镜像配新 schema 需确认兼容性；不兼容时保留数据库现场并暂停用量上报，人工评估后再动作。
- 事后在 `CHANGELOG.md` 登记 Fixed/回滚记录，并补防回归测试。

## 4. CD 定位（如实说明）

**本仓库不做云端全自动部署（无假 CD）。**

- CI（GitHub Actions）**只负责 build 与 publish**：测试、构建镜像、推送到 GHCR。
- **部署由运维在本地主动执行** `terraform apply`（或 `helm upgrade`）触发，时机与参数由人掌控。
- 原因：目标环境是本地/自建 K3s 集群，云端无法直达；保持"构建产物可追溯 + 部署动作有人签字"的边界。
- 若未来接入可达集群的 CD，需另行评审（凭据管理、灰度策略、回滚自动化），不默许现状外推。

## 5. Kind 冒烟说明

- CI 的 `kind-smoke` job 在每次 PR/push 上用 `helm/kind-action` 起一次性 Kind 集群：构建 `ai-usage-billing:ci` → `kind load` → Helm 安装（含内置 PostgreSQL）→ rollout 等待 → `app.cli seed` → port-forward 后跑 `scripts/smoke_cluster.sh`。
- 本地复现同一路径：

  ```bash
  kind create cluster --name kind
  docker build -t ai-usage-billing:ci .
  kind load docker-image ai-usage-billing:ci --name kind
  helm upgrade --install billing deploy/helm/billing -n billing --create-namespace \
    --set image.repository=ai-usage-billing --set image.tag=ci \
    --set image.pullPolicy=IfNotPresent \
    --set adminToken=dev-admin-token --set postgres.password=dev-pg-password --wait
  kubectl -n billing rollout status deploy/billing --timeout=180s
  kubectl -n billing exec deploy/billing -- python -m app.cli seed
  kubectl -n billing port-forward svc/billing 8000:8000 &
  BASE_URL=http://127.0.0.1:8000 ADMIN_TOKEN=dev-admin-token bash scripts/smoke_cluster.sh
  ```

- 冒烟脚本九步全过退出 0，任何一步失败非零退出；它是发布门禁的一部分（CI 中 kind-smoke 失败会挡住 merge）。

## 6. 敏感值管理

- **任何真实凭证不入库**：`adminToken`、`postgres.password`、外部数据库连接串、LiteLLM 网关密钥等一律不提交到 git。
- 注入方式（任选其一，生产推荐前者）：
  - **`--set` / `--set-file` 即时注入**：`helm upgrade ... --set adminToken=$ADMIN_TOKEN --set postgres.password=$PG_PASSWORD`，值来自本地环境变量或密码管理器；CI 冒烟中的 `ci-admin-token` / `ci-pg-password` 是一次性测试值，不属敏感。
  - **外部 Secret**：Chart 支持 `config.databaseUrl` 走外部库连接串；也可预先 `kubectl create secret`，部署时由外部 Secret 引用（避免命令行历史泄露）。
- `.env.example` 只放键名与占位符；真实 `.env` 已被 `.gitignore` 排除，新增配置项时同步维护示例文件。
- 泄露处置：立即轮换凭证（admin token、数据库密码、API Key 均支持），再按第 3 节评估是否回滚受影响版本。
