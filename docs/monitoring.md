# 监控与告警处置手册

> 面向值班/运维。配套资产：`deploy/monitoring/`（Grafana 面板 + Alertmanager 路由）、
> `deploy/terraform/modules/observability/`（kube-prometheus-stack）。
> 基础运维（健康检查、对账、备份、迁移）见 `docs/operations.md`，本文只写监控侧的
> 判断与处置。命令默认在 WSL 内执行；操作集群前先
> `. /mnt/d/work_space/lot_flare/lab/k8s/set-k3d-env.sh`。

## 1. 告警链路一览

```text
billing chart 0.2.0（PrometheusRule，5 条业务告警 + ServiceMonitor 抓取指标）
  → Prometheus（ruleSelectorNilUsesHelmValues=false：加载全命名空间的规则）
  → Alertmanager（deploy/monitoring/alertmanager-routing.yaml：分级路由 + 收敛）
  → critical-log / default-log（webhook 占位 http://localhost:5001/，生产接企业微信/钉钉/邮件）
```

- 面板：`deploy/monitoring/dashboards/billing-overview.json`（Grafana sidecar 加载，
  接线见 `deploy/monitoring/README.md` §1）。
- 对账失败不单独设业务规则：`python -m app.cli reconcile` 异常时退出码 1（见
  operations.md §2），CronJob 失败由 kube-prometheus-stack 默认规则 `KubeJobFailed`
  覆盖（observability 模块已开 `defaultRules.create=true`）。

## 2. 告警处置表（5 条，与 Chart PrometheusRule 同名）

> ✅ **名称已对齐**（2026-12-29）：下表 7 条告警与 billing chart 0.2.0
> `templates/prometheusrule.yaml` 的 `alert` 名一一对应（chart 为唯一事实源）；
> apply 后可用 `kubectl -n billing get prometheusrule -o yaml` 复核。
> 结构：2.1–2.3 业务健康三层（不可达 / 5xx 占比 / 延迟），2.4 业务失败，
> 2.5–2.7 消费链路与工作负载（积压 / PodNotReady / 对账 Job 失败）。

### 2.1 BillingServiceUnavailable

| 项 | 内容 |
|---|---|
| 触发条件 | billing 的抓取目标连续 2 分钟全部 down：服务进程不可达或 Pod 未就绪（`/readyz` 失败多为数据库连不上） |
| PromQL 参考 | `max(up{job=~"billing.*"}) == 0`（job 名以 ServiceMonitor relabel 后为准）持续 2m |
| severity | critical → `critical-log` 通道 |
| 值班动作 | ① `kubectl -n billing get pods` 看 Ready/RESTARTS；② CrashLoop/未就绪 → `kubectl -n billing describe pod <p>` 与 `logs --previous` 定位（重点看 DB 连接报错）；③ 内置 PG 异常 → `kubectl -n billing get pvc,pod -l app.kubernetes.io/instance=billing`；④ 恢复后 `kubectl -n billing port-forward svc/billing 8000:8000` + `curl :8000/readyz` 验证 200；⑤ 发布引入 → `kubectl -n billing rollout undo deployment/billing`，修复后重新发布 |
| 关联 Runbook | `docs/operations.md` §1（健康检查）、§7（迁移与回滚）；伴随消费告警时看本文 §3 |

### 2.2 BillingHighErrorRate

| 项 | 内容 |
|---|---|
| 触发条件 | 10 分钟内 5xx 占总请求比例持续超过 5% |
| PromQL 参考 | `sum(rate(http_request_duration_seconds_count{app_kubernetes_io_name="billing",status_code=~"5.."}[5m])) / clamp_min(sum(rate(http_request_duration_seconds_count{app_kubernetes_io_name="billing"}[5m])), 1e-9) > 0.05` 持续 10m |
| severity | critical → `critical-log` 通道 |
| 值班动作 | ① 面板 "HTTP RPS by status" 看影响面与起始时间；② 按时间窗过滤日志、取 `rid`（X-Request-ID）串联网关侧定位单请求；③ 区分 500（应用异常，看 traceback）与 503（上游/DB 不可用，参考 2.1 的 DB 排查）；④ DB 锁等待/连接池耗尽 → operations.md §9 写热点；⑤ 发布后立即出现 → `rollout undo`；⑥ 处置后观察 5xx 比例回落至 0 |
| 关联 Runbook | `docs/operations.md` §1（请求日志/rid）、§7（回滚）、§9（容量） |

### 2.3 BillingHighLatency

| 项 | 内容 |
|---|---|
| 触发条件 | 请求延迟 p95 连续 10 分钟高于 1s |
| PromQL 参考 | `histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{app_kubernetes_io_name="billing"}[5m]))) > 1` 持续 10m |
| severity | warning → `default-log` 通道 |
| 值班动作 | ① 面板 Pod CPU/内存：贴住 limits → 经 `billing_helm_values` 调 `resources`（Terraform 变更，走 plan 评审）；② 非资源瓶颈 → 查 DB 慢查询/锁（operations.md §9：单租户高频扣费串行化到钱包行锁）；③ 对比 Locust 压测基线判断是否容量拐点，是则排扩容/分片评估；④ 持续恶化或逼近超时预算 → 按 2.2 升级处理 |
| 关联 Runbook | `docs/operations.md` §9（容量与写热点）；`docs/iac.md` §2.2（HPA 前置条件） |

### 2.4 BillingBusiness4xxRate

| 项 | 内容 |
|---|---|
| 触发条件 | 10 分钟内支付类失败（402 拦截 / 409 幂等冲突 / 503 上游失败）速率持续超过 0.1 次/秒 |
| PromQL 参考 | `sum(rate(http_request_duration_seconds_count{app_kubernetes_io_name="billing",status_code=~"402\|409\|503"}[5m])) > 0.1` 持续 10m |
| severity | warning → `default-log` 通道 |
| 值班动作 | ① 402 大概率是租户余额耗尽（**业务预期行为**）：面板 "Usage events by outcome" 看 rejected 占比，确认后按 operations.md §4 的 `insufficient_funds` 行处理（通知充值，调用方用相同 `event_id` 重试）；② 409：检查调用方是否重复/错误重放（event_id、Idempotency-Key 用法），参考 operations.md §8 幂等演练；③ 503：查网关与推理上游（`X-Mock-Fail` 类故障注入要关掉）；④ 大面积 402 且租户有余额 → 核对价目表/低余额阈值是否有误变更（`GET /admin/v1/overview`） |
| 关联 Runbook | `docs/operations.md` §4（low_balance / insufficient_funds / overdraft 行）、§3（对账）、§8（幂等与回调演练） |

### 2.5 BillingConsumerLagHigh

| 项 | 内容 |
|---|---|
| 触发条件 | 消费组 `billing-usage` 积压超过 100 条且 2 分钟未回落（实验室灵敏度，便于演练触发；生产建议调至 1000 条 / 15m，改 chart 的 PrometheusRule 阈值即可） |
| PromQL 参考 | `max(kafka_consumergroup_lag{group="billing-usage"}) > 100` 持续 2m（Strimzi 自带 kafka-exporter 的分组 label 为 `group`；若换 danielqsj/kafka-exporter 则为 `consumergroup`，以实际部署为准） |
| severity | warning → `default-log` 通道 |
| 值班动作 | 转本文 §3 SOP：先分界"consumer 挂了 / 处理慢 / 上游突发"，再按表处置；追平无望时提前准备对账补偿（retention 只有 7 天） |
| 关联 Runbook | 本文 §3（SOP）；`docs/operations.md` §3（对账与调账约束）、§8（spool/重放演练） |

### 2.6 BillingPodNotReady

| 项 | 内容 |
|---|---|
| 触发条件 | billing chart 的某个 Pod 持续 5 分钟 NotReady（kube-state-metrics） |
| PromQL 参考 | `kube_pod_status_ready{condition="false",namespace="billing"} == 1 and on(namespace,pod) kube_pod_labels{label_app_kubernetes_io_name="billing"}` 持续 5m |
| severity | critical → `critical-log` 通道 |
| 值班动作 | 与 2.1 联动：`kubectl -n billing describe pod <p>` 看就绪探针失败原因（多为 `/readyz` 失败 → DB 拒连）；发布引入 → `rollout undo`；区分"单 Pod 异常"与"全部不可达"（后者升级 2.1 处理） |
| 关联 Runbook | `docs/operations.md` §1（健康检查） |

### 2.7 BillingReconcileJobFailed

| 项 | 内容 |
|---|---|
| 触发条件 | 对账 CronJob（`billing-reconcile`）的 Job 失败——退出码 1 即发现对账 issue |
| PromQL 参考 | `kube_job_failed{namespace="billing",job_name=~"billing-reconcile.*"} > 0` 持续 5m |
| severity | warning → `default-log` 通道 |
| 值班动作 | 按 operations.md §3 的 `issues[].code` 处置表逐项排查（balance_mismatch / frozen_mismatch / usage_amount_mismatch）；**禁止**直接 UPDATE 钱包，调账一律走 `wallet/adjust` 带幂等键与说明留痕 |
| 关联 Runbook | `docs/operations.md` §3（对账与故障定位） |

### 总览

| 告警 | severity | 一句话触发 | 一句话动作 |
|---|---|---|---|
| BillingServiceUnavailable | critical | 抓取目标 2 分钟全 down | 看 Pod/DB → 就绪探针恢复 → 必要时回滚 |
| BillingHighErrorRate | critical | 5xx 占比 >5% 持续 10m | rid 定位 → 区分应用/DB/上游 → 回滚或修复 |
| BillingHighLatency | warning | p95 >1s 持续 10m | 资源 or 锁 → 调 resources / 查慢查询 |
| BillingBusiness4xxRate | warning | 402/409/503 >0.1/s 持续 10m | 多为欠费拦截 → 通知充值；409 查调用方幂等 |
| BillingPodNotReady | critical | 单 Pod NotReady 5 分钟 | describe 看探针失败原因 → DB/发布问题分界 |
| BillingReconcileJobFailed | warning | 对账 Job 失败（退出码 1） | 按 issues[].code 处置表排查，禁止直改钱包 |
| BillingConsumerLagHigh | warning | 消费积压 >100 条 2m（生产建议 1000/15m） | §3 SOP 分界处置，防 7 天 retention 丢数 |

## 3. 消费 lag 排查 SOP

### 3.1 确认与定界（先看曲线形态，再动手）

1. **面板**（billing-overview → "Kafka consumer lag"）：
   - 瞬时尖峰后回落 → producer 突发（压测/重放），只记事件不动手；
   - 持续爬升不回落 → 消费停滞或消费速率 < 生产速率，继续定位。
2. **消费组状态**：有 Kafka UI（kafbat/akhq，指向 `my-cluster-kafka-bootstrap:9092`）时
   打开 Consumer Groups → `billing-usage`，看每分区 lag 与成员数——**成员数 0 即
   consumer 挂了**，直接跳 3.2 第 1 行。
3. **指标核对**（Prometheus）：
   - `kafka_consumergroup_lag{consumergroup="billing-usage"}`：分区级 lag；
   - `sum(rate(billing_usage_events_total[5m]))`：消费产出速率（=处理能力）。
4. **命令行直查**（用 Strimzi 镜像起一次性 Pod，无需本地 Kafka 工具；镜像 tag 按
   `kubectl -n kafka get kafka my-cluster -o jsonpath='{.spec.kafka.version}'` 对齐）：

```bash
kubectl -n kafka run -it --rm lag-check --restart=Never --image=quay.io/strimzi/kafka:latest \
  -- /opt/kafka/bin/kafka-consumer-groups.sh \
  --bootstrap-server my-cluster-kafka-bootstrap:9092 --describe --group billing-usage
```

### 3.2 常见原因与处置

| 现象（3.1 的证据） | 常见原因 | 处置 |
|---|---|---|
| 成员数 0 / Pod 重启循环 | consumer 挂了：DB 拒连、API Key 失效（401/403）、CrashLoop | `kubectl -n billing get pods`；`logs --previous` 看退出原因；修复配置/凭据后等拉起，lag 应自动回落 |
| 成员在、lag 稳定爬升、事件速率低 | 处理慢：单条同步 DB 写/HTTP 调用、慢查询、锁等待 | 查慢查询与锁（operations.md §9）；短期 `kubectl -n billing scale deploy/<consumer> --replicas=N`（分区数=3，>3 副本无增益）；根治需批处理/并行优化 |
| lag 突增后缓慢回落 | topic 突发积压：producer 批量重放/压测 | 确认事件带 `event_id` 幂等（重放安全），保持消费不间断等追平；同时确认网关 spool 没有叠加放大 |
| 成员反复进出、lag 锯齿 | rebalance 风暴：探针误杀 / session timeout / 副本同时滚动 | 检查探针阈值；逐个滚动重启；如 consumer 支持 group instance id 则固定 |
| lag 巨大但最旧消息年龄接近 7 天 | offset 越过 retention（`retention.ms=604800000`） | **已丢数据**：立即按 operations.md §3 跑 `reconcile` 定差额 → 走 `wallet/adjust` 带说明与幂等键调账留痕；评估 producer 侧重放补偿 |

### 3.3 处置命令速查

```bash
# consumer Pod 名以 chart 0.2.0 实际渲染为准（下称 billing-consumer）
kubectl -n billing get pods | grep -i consumer
kubectl -n billing logs deploy/billing-consumer --tail=200
kubectl -n billing rollout restart deploy/billing-consumer
# 扩消费并行度（上限=分区数 3）
kubectl -n billing scale deploy/billing-consumer --replicas=3
```

处置后观察 30 分钟：面板 lag 持续回落 + `billing_usage_events_total` 速率恢复；
无改善则升级人工介入——上游网关具备 spool/重放能力（operations.md §8），必要时
临时限流 producer 侧，优先保住"7 天内追平"这条线。

### 3.4 兜底判断：何时从"追 lag"切换到"对账补偿"

按当前消费速率估算追平耗时，若 `最旧待消费消息年龄 + 估算追平耗时 > 6 天`
（retention 7 天留 1 天余量），停止追 lag 的执念，直接进入 3.2 最后一行的对账补偿
预案，并把事件记录进故障复盘。

## 4. 分级与收敛策略

### 4.1 severity 分级

| severity | 定义 | 通道 | 期望响应 |
|---|---|---|---|
| critical | 资损风险或服务不可用：ServiceUnavailable、HighErrorRate | `critical-log` | 立即响应（生产接电话/短信或 IM @所有人） |
| warning | 劣化但未中断：HighLatency、PaymentFailures、ConsumerLag | `default-log` | 当日内处理（IM 群通知） |
| 未匹配/其他 | — | `default-log` 兜底 | 按内容判断 |

### 4.2 收敛参数与理由（deploy/monitoring/alertmanager-routing.yaml）

| 参数 | 取值 | 理由 |
|---|---|---|
| `group_by` | `[alertname, namespace]` | 同名 + 同命名空间合并成一条通知：pod 重启引发的连环告警不轰炸值班，又保留 namespace 维度看影响面 |
| `group_wait` | 30s | 首条告警后等 30s 收拢同批关联告警（服务重启时 Unavailable + HighErrorRate 几乎同时触发） |
| `group_interval` | 5m | 同组**新增**告警的最小通知间隔，防高频抖动刷屏 |
| `repeat_interval` | 4h | 未恢复告警 4 小时重发：一个班次最多提醒 2 次，平衡"别骚扰"与"别遗忘"；critical 超 8h 未恢复应升级处置而不是等通知 |
| inhibit | 同 namespace critical 抑制 warning | critical 处置期间不收同命名空间 warning 噪音；需要 warning 上下文时可删该规则 |

### 4.3 收不到/收太多告警时的自查

1. 规则没触发？Prometheus UI → Alerts/Rules 看规则状态与最近一次评估；
2. 触发了没送达？`kubectl -n monitoring port-forward svc/alertmanager-operated 9093:9093`
   后打开 UI 看 alert 是否到达、被哪条路由/抑制规则处理；
3. webhook 侧：占位 `http://localhost:5001/` 在 Alertmanager Pod 内不可达（见
   deploy/monitoring/README.md §3 的说明），本地联调起收包服务：

```bash
python3 - <<'EOF'
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        print(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.send_response(200); self.end_headers()
HTTPServer(("0.0.0.0", 5001), H).serve_forever()
EOF
```

4. 收太多：优先查 label 是否导致分组过细（如按 pod 分组），或抖动类告警缺 `for`
   持续时长，而不是盲目调大 repeat_interval。
