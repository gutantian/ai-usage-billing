output "release_name" {
  description = "kube-prometheus-stack release 名称"
  value       = helm_release.kube_prometheus_stack.name
}

output "namespace" {
  description = "监控栈所在命名空间"
  value       = helm_release.kube_prometheus_stack.namespace
}

output "helm_status" {
  description = "Helm release 状态（如 DEPLOYED）"
  value       = helm_release.kube_prometheus_stack.status
}

output "grafana_port_forward" {
  description = "本地访问 Grafana 的 port-forward 命令（默认登录 admin / grafana_admin_password）"
  value       = "kubectl -n monitoring port-forward svc/${helm_release.kube_prometheus_stack.name}-grafana 3000:80"
}
