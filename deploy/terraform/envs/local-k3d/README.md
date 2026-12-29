# local-k3d：Terraform 环境层（WSL k3d 集群 lab）

用 Terraform 接管计费服务（本地 Helm chart）+ Strimzi KafkaTopic，并可选部署
kube-prometheus-stack 监控栈。**本目录当前只完成了 init/fmt/validate 静态验证，
plan/apply 由主线执行。**

## 模块结构

```text
deploy/terraform/
├── .gitignore                  # state、terraform.tfvars（敏感值）不入库
├── modules/
│   ├── billing/                # helm_release "billing"（本地 chart deploy/helm/billing）
│   │   │                       #   + kubernetes_manifest KafkaTopic billing-usage-events
│   │   ├── main.tf             # 默认 values：adminToken / postgres / image.tag / replicaCount
│   │   ├── variables.tf        # 详见下表
│   │   └── outputs.tf
│   └── observability/          # helm_release "kube-prometheus-stack"（版本 pin 62.3.0）
│       ├── main.tf             # 小规格默认值：retention 2d、内存 requests、全量 ServiceMonitor/PrometheusRule
│       ├── variables.tf
│       └── outputs.tf
└── envs/
    └── local-k3d/              # 本文件所在：k3d-lab 集群的环境组合层
        ├── versions.tf         # provider 版本 + 远程 state 迁移说明（注释掉的 cloud block）
        ├── variables.tf
        ├── main.tf             # provider（k3d-lab context）+ 两个 module
        ├── outputs.tf
        ├── terraform.tfvars.example
        └── README.md
```

环境层职责：固定集群 context（`k3d-lab`）、决定 billing 各开关的取值（本地：内置
PG、consumer 关、topic 纳管）、把 `deploy/monitoring/` 的 Alertmanager 路由接进
observability 模块。换环境（dev/staging）时复制本目录改取值，模块不动。

## 使用流程（全部在 WSL 内）

前置：每开一个新 WSL 会话，先修 kubeconfig 与代理（脚本把 server 指到
k3d-lab-server-0 容器 IP，并把容器/Pod 网段加入 NO_PROXY）：

```bash
. /mnt/d/work_space/lot_flare/lab/k8s/set-k3d-env.sh
cd /mnt/d/work_space/lot_flare/lab/jifei_project/deploy/terraform/envs/local-k3d
```

1. **准备变量**：`cp terraform.tfvars.example terraform.tfvars`，填入敏感值
   （或用 `TF_VAR_admin_token=...` 等环境变量注入，敏感值不入库）。
2. **初始化**：`terraform init`。国内网络直连 registry 失败时先
   `export HTTPS_PROXY=http://127.0.0.1:7890 HTTP_PROXY=http://127.0.0.1:7890`
   再 init（WSL mirrored 网络可达 Windows 侧 Clash）。
3. **静态检查**：`terraform fmt -recursive ../.. && terraform validate`。
4. **评审**：`terraform plan -out=tfplan`（billing 会创建 namespace billing、
   Helm release、kafka 命名空间下的 KafkaTopic；首次 plan 会要求填敏感变量）。
5. **应用**：`terraform apply tfplan`，之后 `kubectl -n billing get pods` 与
   `kubectl -n kafka get kafkatopic billing-usage-events` 验收。
6. **销毁**：`terraform destroy`（注意：helm uninstall 不删内置 PG 的 PVC，
   需要时 `kubectl -n billing delete pvc -l app.kubernetes.io/instance=billing`）。

> ⚠️ state 中包含明文的 Helm values（admin_token、数据库密码等）——敏感变量
> `sensitive` 只影响显示，**不加密 state**。远程 state 迁移（见下）后依赖
> HCP Terraform 的访问控制；生产建议改用 External Secrets/Vault 注入敏感值，
> 模块的 `helm_values`/`values` 均可整体透传。

## 远程 state 迁移（HCP Terraform）

当前 backend 为本地。迁到 HCP Terraform（免费版足够）：

1. `terraform login`（浏览器授权，token 写入 `~/.terraform.d/credentials.tfrc.json`）；
2. 取消 `versions.tf` 中 `cloud {}` block 的注释，填 organization/workspace；
3. `terraform init -migrate-state`（本地 state 原地迁到云端，此后本地无 tfstate）。

详细步骤与考点见仓库外笔记：`D:\work_space\lot_flare\terraform-004-环境准备.md`。

## 与 deploy-billing.sh 手动安装的关系

此前用 `deploy-billing.sh` / `helm upgrade --install billing deploy/helm/billing ...`
手动安装过的话，**同一 release 名不能被 Terraform 直接接管**（helm_release 会与
手动 release 冲突）。迁移步骤：

```bash
# 1) 确认手动 release 名与 namespace（通常是 billing/billing）
helm list -A | grep billing
# 2) 卸载手动 release（保留数据卷按需决定）
helm uninstall billing -n billing
# 3) 由 Terraform 接管（values 等价物已写进 modules/billing 的默认 values + tfvars）
terraform plan -out=tfplan && terraform apply tfplan
```

如果手动安装还创建过 KafkaTopic `billing-usage-events`（非 Terraform 管理），
先 `kubectl -n kafka delete kafkatopic billing-usage-events`，再由 Terraform 重建
（topic 数据会丢，正式数据需先迁移/确认可重建）。

## 手册互链

- 告警处置与消费 lag 排查：`docs/monitoring.md`
- 面板/告警接线（Grafana sidecar、Alertmanager values）：`deploy/monitoring/README.md`
- Chart 与运维基础：`deploy/helm/billing/values.yaml`、`docs/operations.md`
