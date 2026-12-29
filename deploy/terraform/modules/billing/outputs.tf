output "release_name" {
  description = "billing Helm release 名称"
  value       = helm_release.billing.name
}

output "namespace" {
  description = "billing 所在命名空间"
  value       = helm_release.billing.namespace
}

output "helm_status" {
  description = "Helm release 状态（如 DEPLOYED）"
  value       = helm_release.billing.status
}

output "kafka_topic" {
  description = "Terraform 纳管的用量事件 topic 名（kafka_topic_enabled=false 时为 null）"
  value       = var.kafka_topic_enabled ? kubernetes_manifest.usage_topic[0].manifest.metadata.name : null
}
