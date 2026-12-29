output "billing_release" {
  description = "billing release 名称/命名空间"
  value       = "${module.billing.release_name}/${module.billing.namespace}"
}

output "billing_helm_status" {
  description = "billing release 状态（如 DEPLOYED）"
  value       = module.billing.helm_status
}

output "kafka_topic" {
  description = "Terraform 纳管的用量事件 topic（kafka_topic_enabled=false 时为 null）"
  value       = module.billing.kafka_topic
}

output "observability_helm_status" {
  description = "kube-prometheus-stack release 状态（enable_observability=false 时为 null）"
  value       = var.enable_observability ? module.observability[0].helm_status : null
}

output "grafana_port_forward" {
  description = "本地访问 Grafana 的命令（enable_observability=false 时为 null）"
  value       = var.enable_observability ? module.observability[0].grafana_port_forward : null
}
