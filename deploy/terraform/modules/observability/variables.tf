variable "release_name" {
  description = "Helm release 名称（Grafana/Prometheus Service 名会带该前缀）"
  type        = string
  default     = "kube-prometheus-stack"
}

variable "values" {
  description = <<-EOT
    附加 values，优先级高于模块默认值（merge 浅合并，右侧优先）。
    alertmanager 路由（alertmanager.config）、grafana sidecar（grafana.sidecar.dashboards）等
    从这里透传；envs/local-k3d 已默认接好这两项（复用 deploy/monitoring/ 下的文件）。
  EOT
  type        = map(any)
  default     = {}
}

variable "grafana_admin_password" {
  description = "Grafana admin 密码；敏感值不入库"
  type        = string
  sensitive   = true
}
