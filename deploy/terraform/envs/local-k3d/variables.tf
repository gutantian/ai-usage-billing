variable "kubeconfig" {
  description = "kubeconfig 路径（WSL 内默认 ~/.kube/config）。操作集群前先 source set-k3d-env.sh"
  type        = string
  default     = "~/.kube/config"
}

variable "image_tag" {
  description = "计费服务镜像 tag（需先构建并导入 k3d 集群：k3d image import）"
  type        = string
  default     = "0.1.0"
}

variable "admin_token" {
  description = "计费管理员 Token（X-Admin-Token）；敏感值不入库"
  type        = string
  sensitive   = true
}

variable "postgres_password" {
  description = "内置 PostgreSQL 密码；敏感值不入库"
  type        = string
  sensitive   = true
}

variable "consumer_api_key" {
  description = "consumer 上报用量使用的计费 API Key；敏感值不入库。consumer 未启用时保持 null"
  type        = string
  sensitive   = true
  default     = null
}

variable "enable_observability" {
  description = "是否部署 kube-prometheus-stack（本地 k3d 默认先不装；开启前确认节点资源）"
  type        = bool
  default     = false
}

# ── 可选扩展（默认留空即可）────────────────────────────────────────────────

variable "grafana_admin_password" {
  description = "Grafana admin 密码；敏感值不入库。enable_observability=true 时必填"
  type        = string
  sensitive   = true
  default     = null
}

variable "billing_helm_values" {
  description = "透传给 billing chart 的附加 values（chart 0.2.0 新开关从这里下发；浅合并，右侧优先）"
  type        = map(any)
  default     = {}
}

variable "observability_values" {
  description = "透传给 kube-prometheus-stack 的附加 values（浅合并，右侧优先）"
  type        = map(any)
  default     = {}
}
