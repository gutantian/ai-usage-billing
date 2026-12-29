###############################################################################
# 可观测性模块：kube-prometheus-stack（Prometheus + Alertmanager + Grafana）
#
# 面向本地 k3d lab 的小规格默认值；面板/告警的接线方式见 deploy/monitoring/README.md：
#   - Grafana 面板：grafana.sidecar.dashboards.enabled + label grafana_dashboard=1 的 ConfigMap
#   - Alertmanager 路由/收敛：alertmanager.config（envs/local-k3d 里透传
#     deploy/monitoring/alertmanager-routing.yaml）
###############################################################################

locals {
  defaults = {
    # 内置 Kubernetes 基础告警（NodeDown、PodCrashLooping、KubeJobFailed 等），
    # billing 自身的业务告警由 chart 0.2.0 的 PrometheusRule 提供
    defaultRules = { create = true }

    grafana = {
      adminPassword = var.grafana_admin_password
      resources = {
        requests = { memory = "128Mi" }
      }
    }

    alertmanager = {
      alertmanagerSpec = {
        resources = {
          requests = { memory = "128Mi" }
        }
      }
    }

    prometheus = {
      prometheusSpec = {
        retention = "2d"
        resources = {
          requests = { memory = "512Mi" }
        }

        # 抓取所有命名空间的 ServiceMonitor（含 billing 命名空间下 chart 发布的），
        # 不再要求带本 release 的 label
        serviceMonitorSelectorNilUsesHelmValues = false

        # 同理：让 Prometheus 选中 billing chart 发布的 PrometheusRule（业务告警规则），
        # 否则 ruleSelector 默认带 release label，billing 的规则不会被加载
        ruleSelectorNilUsesHelmValues = false
      }
    }
  }
}

resource "helm_release" "kube_prometheus_stack" {
  name             = var.release_name
  namespace        = "monitoring" # 按监控栈惯例固定；如需调整可抽成变量
  create_namespace = true

  repository = "https://prometheus-community.github.io/helm-charts"
  chart      = "kube-prometheus-stack"

  # 版本 pin 62.3.0（安装前用 helm search 验证：
  #   helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
  #   helm search repo prometheus-community/kube-prometheus-stack --versions | head）
  # 已做的只读核实（2026-12，直连 index/Chart.yaml）：
  #   - 62.3.0 存在于官方仓库：appVersion v0.76.0，kubeVersion >=1.19（k3s v1.35 满足），
  #     grafana 子 chart 8.4.*（Grafana 11，兼容 deploy/monitoring 的 schemaVersion 39 面板）
  #   - 最新已到 96.x：如需新特性可升 pin，但需回归验证 CRD/PrometheusRule 兼容性
  # 安装注意：62.3.0 的子 chart（grafana/kube-state-metrics 等）来自 github.io 系仓库，
  # WSL 直连可能失败，apply 时保持 Clash 代理可用（set-k3d-env.sh 已设 NO_PROXY 豁免集群网段）。
  version = "62.3.0"

  wait    = true
  timeout = 600

  # values 接收原始 YAML 字符串列表（helm provider ~> 2.16 / 实测 v2.17.0 无 values_yaml
  # 参数，schema 已用 `terraform providers schema` 核实）
  values = [yamlencode(merge(local.defaults, var.values))]
}
