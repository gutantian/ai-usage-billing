variable "namespace" {
  description = "计费服务所在命名空间（由 helm_release 负责创建）"
  type        = string
  default     = "billing"
}

variable "release_name" {
  description = "Helm release 名称"
  type        = string
  default     = "billing"
}

variable "image_tag" {
  description = "计费服务镜像 tag（需先构建并导入 k3d 集群：k3d image import）"
  type        = string
  default     = "0.1.0"
}

variable "admin_token" {
  description = "管理员 Token（X-Admin-Token），经 Chart Secret 注入；敏感值不入库"
  type        = string
  sensitive   = true
}

variable "postgres_enabled" {
  description = "是否使用 Chart 内置 PostgreSQL（本地演示 true；生产建议 false + 外部托管库）"
  type        = bool
  default     = true
}

variable "postgres_password" {
  description = "内置 PostgreSQL 密码；敏感值不入库"
  type        = string
  sensitive   = true
}

variable "consumer_enabled" {
  description = "是否启用 Kafka 用量事件 consumer（chart 0.2.0 的 consumer 开关；键名以 0.2.0 values.yaml 为准）"
  type        = bool
  default     = false
}

variable "consumer_api_key" {
  description = "consumer 上报用量使用的计费 API Key（consumer_enabled=true 时提供）；敏感值不入库"
  type        = string
  sensitive   = true
  default     = null
}

variable "kafka_topic_enabled" {
  description = "是否由 Terraform 纳管用量事件 KafkaTopic（billing-usage-events，位于 kafka 命名空间）"
  type        = bool
  default     = true
}

variable "helm_values" {
  description = <<-EOT
    透传给 chart 的附加 values，优先级高于模块默认值（merge 浅合并，右侧优先）。
    chart 0.2.0 的新开关（autoscaling/pdb/networkPolicy/monitoring/cronJobs 等）从这里下发，
    例如：{ monitoring = { enabled = true }, autoscaling = { enabled = true } }。
    注意：覆盖嵌套对象（image/postgres/consumer 等）时需整体提供所需的键。
  EOT
  type        = map(any)
  default     = {}
}
