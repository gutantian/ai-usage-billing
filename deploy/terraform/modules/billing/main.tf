###############################################################################
# 计费服务模块：本地 Helm chart release + Strimzi KafkaTopic
#
# 前置（k3d lab）：
#   - 镜像需先构建并导入集群：docker build -t ai-usage-billing:<tag> . && k3d image import ...
#   - 集群内已有 Strimzi Kafka（namespace kafka，cluster my-cluster）
###############################################################################

locals {
  # 模块默认 values：只覆盖 Chart 的基础接口（与 0.1.0/0.2.0 均兼容），全部可被
  # var.helm_values 覆盖（merge 右侧优先）。
  # 注意 merge 是**浅合并**：helm_values 里出现 image/postgres 这类嵌套对象时会整体替换，
  # 因此覆盖嵌套对象时必须带上全部需要的键（如 postgres 需同时带 enabled/password）。
  # chart 0.2.0 新增的 autoscaling/pdb/networkPolicy/monitoring/cronJobs 等开关不在此
  # 硬编码，一律经 var.helm_values 透传，避免依赖 chart 升级进度。
  default_values = {
    adminToken   = var.admin_token
    replicaCount = 1
    image = {
      tag = var.image_tag
    }
    postgres = {
      enabled  = var.postgres_enabled
      password = var.postgres_password
    }
  }

  # consumer（chart 0.2.0 新增）默认 values：仅在 var.consumer_enabled 时注入；
  # 键名（consumer.enabled / consumer.apiKey）以 chart 0.2.0 的 values.yaml 为准，
  # 不一致时保持 consumer_enabled=false 并用 var.helm_values 整体透传 consumer 对象。
  consumer_values = var.consumer_enabled ? {
    consumer = merge(
      { enabled = true },
      var.consumer_api_key != null ? { apiKey = var.consumer_api_key } : {},
    )
  } : {}
}

resource "helm_release" "billing" {
  name             = var.release_name
  namespace        = var.namespace
  create_namespace = true

  # 本地 chart（模块相对路径），不固定 version；chart 接口演进经 var.helm_values 适配
  chart = "${path.module}/../../../helm/billing"

  # 等待 Deployment 就绪（探针 /healthz、/readyz）
  wait = true

  # values 接收原始 YAML 字符串列表（helm provider ~> 2.16 / 实测 v2.17.0 无 values_yaml
  # 参数，schema 已用 `terraform providers schema` 核实）。右侧优先的浅合并：
  # var.helm_values 可覆盖模块默认值。
  values = [yamlencode(merge(
    local.default_values,
    local.consumer_values,
    var.helm_values,
  ))]
}

# 用量事件 topic：/v1/usage/events 异步链路（producer/consumer）的落点。
# - 命名空间固定 kafka：与 Strimzi/my-cluster 同处，集群 CRD 为 kafka.strimzi.io/v1
#   （已核对：kubectl get crd kafkatopics.kafka.strimzi.io -> 仅 v1）。
# - partitions=3 / replicas=3 / min.insync.replicas=2 与集群默认及既有 orders topic 一致。
# - retention.ms=604800000（7 天）：消费积压超过 7 天即数据丢失，
#   对应告警 BillingConsumerLag 的排查 SOP 见 docs/monitoring.md。
resource "kubernetes_manifest" "usage_topic" {
  count = var.kafka_topic_enabled ? 1 : 0

  manifest = {
    apiVersion = "kafka.strimzi.io/v1"
    kind       = "KafkaTopic"
    metadata = {
      name      = "billing-usage-events"
      namespace = "kafka"
      # Strimzi 靠该标签认领 topic（缺失则 operator 忽略、永不 Ready——实测踩坑）
      labels = {
        "strimzi.io/cluster" = "my-cluster"
      }
    }
    spec = {
      topicName  = "billing-usage-events"
      partitions = 3
      replicas   = 3
      config = {
        "min.insync.replicas" = "2"
        "retention.ms"        = "604800000"
      }
    }
  }
}
