# 监控配套资产（deploy/monitoring）

配合 `deploy/terraform/` 的 observability 模块（kube-prometheus-stack）使用：

```text
deploy/monitoring/
├── dashboards/
│   └── billing-overview.json     # Grafana 面板：RPS/延迟/用量事件/预授权/消费 lag/Pod 资源
├── alertmanager-routing.yaml     # Alertmanager 路由与收敛策略（critical/warning 分级）
└── README.md                     # 本文件：接线方式与核对项
```

告警处置手册（值班视角）见 `docs/monitoring.md`。

## 1. 面板怎么被加载（Grafana sidecar）

kube-prometheus-stack 的 Grafana 自带 **grafana-sidecar**：监听带 label
`grafana_dashboard: "1"` 的 ConfigMap，把其中 value 为 dashboard JSON 的 key 自动
装载为面板，免手动导入。values 接线（已由 `envs/local-k3d/main.tf` 默认下发）：

```yaml
grafana:
  sidecar:
    dashboards:
      enabled: true        # 62.3.0 默认已开，这里显式声明便于阅读
      label: grafana_dashboard   # 以下均为 chart 默认值，按需覆盖
      labelValue: "1"
      # searchNamespace: ALL     # 需要发现 monitoring 以外命名空间的 ConfigMap 时打开
```

面板 JSON 里 datasource 写的是 `${DS_PROMETHEUS}` 输入变量——**手动导入**时 Grafana
会弹出数据源选择；但 **sidecar 文件加载不会做该替换**，需先把占位符替换成实际数据源
uid（kube-prometheus-stack 默认 provision 的 Prometheus 数据源 uid 通常为
`prometheus`，可在 Grafana UI 数据源页或 monitoring 命名空间的 datasource ConfigMap
核对），再打成带标签的 ConfigMap：

```bash
cd deploy/monitoring
sed 's/\${DS_PROMETHEUS}/prometheus/g' dashboards/billing-overview.json > /tmp/billing-overview.json

kubectl -n monitoring create configmap billing-overview \
  --from-file=billing-overview.json=/tmp/billing-overview.json
kubectl -n monitoring label configmap billing-overview grafana_dashboard=1

# 面板更新时：
sed 's/\${DS_PROMETHEUS}/prometheus/g' dashboards/billing-overview.json > /tmp/billing-overview.json
kubectl -n monitoring create configmap billing-overview \
  --from-file=billing-overview.json=/tmp/billing-overview.json \
  --dry-run=client -o yaml | kubectl apply -f -
```

> 该 ConfigMap 目前不在 Terraform 管理范围内（先保持运维手动接种的灵活性）；若要
> IaC 化，可在 observability 模块追加 `kubernetes_manifest` 资源。

## 2. 业务 ServiceMonitor / PrometheusRule 怎么被发现

- billing chart（0.2.0 的 monitoring 开关）发布的 ServiceMonitor/PrometheusRule 在
  `billing` 命名空间，**不带** kube-prometheus-stack release 的 label；
- observability 模块默认值已设置
  `prometheus.prometheusSpec.serviceMonitorSelectorNilUsesHelmValues: false` 与
  `ruleSelectorNilUsesHelmValues: false`——不按 release label 过滤，配合 chart 默认的
  全命名空间发现，billing 的抓取目标与告警规则才会被加载（否则 Prometheus 只选带自己
  release label 的对象，业务侧全部静默漏抓）；
- 验证：Prometheus UI → Status → Service Discovery / Rules，或
  `kubectl get servicemonitor,prometheusrule -A`。

## 3. Alertmanager 配置怎么传给 observability 模块

`alertmanager-routing.yaml` **不要直接 kubectl apply**：kube-prometheus-stack 用
Secret 渲染并管理 Alertmanager 配置，手工 apply 会在下次 Terraform apply 时被还原。
正确姿势是作为 chart values（`alertmanager.config`）下发，envs 层已接线：

```hcl
# deploy/terraform/envs/local-k3d/main.tf（已存在，此处为示意）
locals {
  observability_values = {
    grafana = { sidecar = { dashboards = { enabled = true } } }
    alertmanager = {
      # yamldecode 直接复用本目录的配置文件，保证"文档即生效"，不维护两份
      config = yamldecode(file("${path.module}/../../../monitoring/alertmanager-routing.yaml"))
    }
  }
}

module "observability" {
  count  = var.enable_observability ? 1 : 0
  source = "../../modules/observability"
  values = merge(local.observability_values, var.observability_values)
}
```

注意：`alertmanager.config` 会**整体替换** chart 默认路由，所以该文件必须自包含
global/route/receivers。只想临时调试时也可
`kubectl -n monitoring edit secret alertmanager-<release>-config`（下次 apply 会还原）。

配置结构、收敛参数（group_by/group_wait/group_interval/repeat_interval）的取值理由
都写在 `alertmanager-routing.yaml` 的注释里；分级处置与值班动作见 `docs/monitoring.md`。

> 占位 webhook `http://localhost:5001/` 在 Alertmanager **Pod 内**不可达（那是 Pod 自己
> 的 localhost），仅作为结构示例。生产替换为企业微信/钉钉/邮件网关的集群可达 URL；
> 本地联调可把 URL 改成 `http://host.k3d.internal:5001/` 并在 Windows/WSL 侧起个
> 收包服务。

## 4. 指标与 label 约定（上线前必核对）

| 项 | 约定 | 风险与核对方法 |
|---|---|---|
| HTTP 指标过滤 label | `app_kubernetes_io_name="billing"`（`app.kubernetes.io/name` relabel 后下划线形式） | 取决于 chart 0.2.0 ServiceMonitor 的 relabelings；Prometheus UI 查 `{__name__=~"http_request.*"}` 看实际 label，不符则同步改面板与 PrometheusRule |
| 消费 lag 指标 | `kafka_consumergroup_lag`（kafka-exporter） | danielqsj/kafka_exporter 的分组 label 是 `consumergroup`；面板已用 A/B 双查询兼容 `group`/`consumergroup` 两种命名 |
| 业务计数器 label | `billing_usage_events_total{status}`、`billing_reservations_total{action}` | label 值（billed/rejected、authorize/capture/...）以应用埋点为准 |
| 消费组名 | `billing-usage` | 以 chart 0.2.0 consumer 的 group id 配置为准 |

如集群尚未部署 kafka-exporter（lag 指标来源），可选用：

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm -n monitoring install kafka-exporter prometheus-community/kafka-exporter \
  --set kafkaServer=my-cluster-kafka-bootstrap:9092 \
  --set serviceMonitor.enabled=true
# 具体 values 以该 chart README 为准；serviceMonitor.enabled 依赖监控栈 CRD 已装好
```

也可用 Kafka UI（kafbat 等）人工查看消费组 lag，见 docs/monitoring.md §3。
