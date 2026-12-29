###############################################################################
# k3d 集群 lab（WSL 内）的环境组合层：billing + 可选 kube-prometheus-stack
#
# 每次 Terraform 操作（init 除外）前，在 WSL 内先执行：
#   . /mnt/d/work_space/lot_flare/lab/k8s/set-k3d-env.sh
#   —— 作用：把 kubeconfig server 修到 k3d-lab-server-0 容器 IP（WSL mirrored 网络
#   下 0.0.0.0 server 不可用），并把容器/Pod 网段加进 NO_PROXY（避免代理劫持）。
#
# context 名（k3d-lab）可用 `kubectl config current-context` 查询；
# 换集群时同步修改下面两处 config_context。
#
# terraform init 拉 provider 如直连失败（国内网络）：
#   export HTTPS_PROXY=http://127.0.0.1:7890 HTTP_PROXY=http://127.0.0.1:7890
###############################################################################

provider "kubernetes" {
  config_path    = var.kubeconfig
  config_context = "k3d-lab"
}

provider "helm" {
  kubernetes {
    config_path    = var.kubeconfig
    config_context = "k3d-lab"
  }
}

locals {
  # kube-prometheus-stack 的额外接线（enable_observability=true 时随模块下发）：
  # 1) Grafana sidecar：自动加载带 label grafana_dashboard=1 的 ConfigMap
  #    （面板文件见 deploy/monitoring/dashboards/，加载方式见 deploy/monitoring/README.md）
  # 2) Alertmanager 路由/收敛策略：直接复用 deploy/monitoring/alertmanager-routing.yaml，
  #    alertmanager.config 会整体替换 chart 默认路由（所以该文件必须自包含 global/receivers）
  observability_values = {
    grafana = {
      sidecar = {
        dashboards = {
          enabled = true
        }
      }
    }
    alertmanager = {
      config = yamldecode(file("${path.module}/../../../monitoring/alertmanager-routing.yaml"))
    }
  }
}

module "billing" {
  source = "../../modules/billing"

  namespace    = "billing"
  release_name = "billing"

  image_tag = var.image_tag

  # 敏感值从 tfvars / TF_VAR_ 环境变量注入，不入库
  admin_token       = var.admin_token
  postgres_password = var.postgres_password

  # 本地演示用 Chart 内置 PostgreSQL；切外部库时改 false，并经
  # billing_helm_values 传 config.databaseUrl
  postgres_enabled = true

  # consumer 默认不开：chart 0.2.0 的 consumer values 键名确认后再启用
  # （或在 billing_helm_values 里整体透传 consumer 对象，见 terraform.tfvars.example）
  consumer_enabled = false
  consumer_api_key = var.consumer_api_key

  # 用量 topic（billing-usage-events）由本 Terraform 纳管，位于 kafka 命名空间
  kafka_topic_enabled = true

  # chart 0.2.0 新开关（autoscaling/pdb/networkPolicy/monitoring/cronJobs 等）从这里透传
  helm_values = var.billing_helm_values
}

module "observability" {
  count  = var.enable_observability ? 1 : 0
  source = "../../modules/observability"

  release_name           = "kube-prometheus-stack"
  grafana_admin_password = var.grafana_admin_password

  values = merge(local.observability_values, var.observability_values)
}
