# 交付证据归档（Evidence Log）

> 用途：W1–W4 各阶段命令输出的原始留档，面试时作为"已验证"依据；与 README「本机已验证/未验证项」表对应。
> 采集环境：WSL2 Ubuntu 24.04（mirrored 网络）+ Docker 26.1.4 + k3d 集群 `lab`（k3s v1.35.5，1 server + 3 agent）+ Helm v3.22.1。
> 复现入口：`bash lab/k8s/deploy-billing.sh all`（镜像 → 安装 → 冒烟 → 对账）；排障演练 `bash lab/k8s/drill-billing.sh all`。
> 敏感值：admin token / PG 密码存 WSL `~/billing-lab.env`（0600，不入库）。

---

## W1-D2：k3d 集群真实部署（2026-12-29）

### D2-1 镜像准备与导入 k3d

- `ai-usage-billing:0.1.0`：本地构建已存在，直接导入。
- `postgres:16-alpine`：默认镜像加速源 `docker.1ms.run` 卡死（近 5 分钟零事件）→ 终止后改 `docker.m.daocloud.io` 直拉成功并 retag（层去重后秒级完成）。
- `k3d image import ai-usage-billing:0.1.0 postgres:16-alpine -c lab`：`Successfully imported 2 image(s) into 1 cluster(s)`（4 节点全部导入）。

### D2-2 Helm 安装（release=billing，ns=billing，Chart 0.2.0）

```text
NAME: billing
LAST DEPLOYED: Tue Dec 29 12:20:07 2026
STATUS: deployed
REVISION: 1
```

迁移 Job 化按设计工作（重试覆盖 PG 就绪窗口）：

```text
NAME                       READY   STATUS      RESTARTS   AGE   IP           NODE
billing-65d6bdfd49-sgmdz   1/1     Running     0          12s   10.42.6.35   k3d-lab-agent-1
billing-migrate-5nrn6      0/1     Error       0          39s   10.42.6.31   k3d-lab-agent-1   ← 第 1 次尝试（PG 未就绪）
billing-migrate-znpg9      0/1     Completed   0          19s   10.42.6.34   k3d-lab-agent-1   ← 重试成功
billing-postgres-0         1/1     Running     0          39s   10.42.6.33   k3d-lab-agent-1
```

### D2-3 Pod 安全上下文与探针（实测提取）

```text
runAsNonRoot: true / runAsUser: 10001 / runAsGroup: 10001 / fsGroup: 10001
allowPrivilegeEscalation: false / capabilities.drop: [ALL] / seccompProfile: RuntimeDefault
livenessProbe:  /healthz  initialDelay 5s  period 15s  failureThreshold 3
readinessProbe: /readyz   initialDelay 5s  period 10s  failureThreshold 3
```

### D2-4 seed（幂等）

`kubectl exec deploy/billing -- python -m app.cli seed` → `created: true`，价目表 v1 active（`pb_4eec716e9419475e9d724fe5`），demo 租户 `ten_cb7698b35244453a8c8627e8`，余额 $99.986067266（含 3 条示例用量）。

### D2-5 端到端冒烟（`scripts/smoke_cluster.sh`，9 步全过 → `SMOKE OK`）

| 步骤 | 结果 |
|---|---|
| 1 `/healthz` | 200 `status=ok` |
| 2 `/readyz` | 200 `status=ready`（DB 连通） |
| 3 建租户 | `ten_7d1602d50fb44eddbe5ec65e`（slug=smoke-1798518062），raw key 仅返回一次 |
| 4 充值 $10（Idempotency-Key） | 200；账本分录 `topup`，`balance_after=10.00`，幂等键 `topup:ten_…:smoke-…-topup` 落库 |
| 5 预授权 | `res_9c89b283862348b8928f71c8`，冻结 135000 nano（$0.000135，500 in + 100 out 估算） |
| 6 捕获（实际 500/25） | 实扣 **90000 nano（$0.00009）** < 冻结额 → 释放差额；usage 事件 `billed`，价目表 v1 快照 |
| 7 GPU 用量事件 | `llama-3.1-70b-gpu` 900/260/42s → `billed=1`，金额 6169334 nano（$0.006169334，nano 级精度） |
| 8 对账（API） | `"ok":true`，issues/warnings 均空，`balance_nano == ledger_sum_nano`（9993740666） |
| 9 余额快照 | available $9.993740666 |

### D2-6 对账 CLI（`kubectl exec … reconcile`，退出码 0）

2 个租户（smoke + demo）全部 `ok: true`，无 issues/warnings，账本逐笔可对（ledger_entries 3/4，billed_usage_events 2/3）。

---

## W1-D3：排障演练（2026-12-29，`lab/k8s/drill-billing.sh`）

### D3-1 删除 API Pod → 13s 重建

`kubectl delete pod billing-65d6bdfd49-sgmdz` → 新 Pod `billing-65d6bdfd49-4878l` 13s 内 1/1 Running；事件链 `Killing → Created → Pulled (image already present) → Started` 完整。

### D3-2 手动扩缩容 1 → 2 → 1

- `scale --replicas=2` → `deployment "billing" successfully rolled out`，新 Pod 调度到 **k3d-lab-server-0**（跨节点分布，10.42.0.241）。
- 缩回 1 → 多余 Pod `Completed` 正常退出。

### D3-3 错误镜像 tag → ErrImagePull 排障 → rollout undo

```text
billing-67684dbc5c-8n2rh   0/1   ErrImagePull   （tag 9.9.9）
Warning  Failed   …  Failed to pull image "ai-usage-billing:9.9.9": … proxyconnect tcp: dial tcp: lookup host.k3d.internal: no such host
Warning  Failed   …  Error: ImagePullBackOff
```

> 排障要点（真实面试素材）：k3d 节点拉镜像默认经 `host.k3d.internal` 宿主代理；本环境镜像走 preload（`k3d image import`），故正确镜像 `already present on machine`，只有不存在的 tag 才触发外拉并失败。
>
> `kubectl rollout undo` → `deployment "billing" successfully rolled out`，`rollout history` 显示 REVISION 2→3 回退生效。

---

## W1-D4/D5：Terraform 接管（2026-12-29）

```text
$ terraform apply -auto-approve        # helm_release + KafkaTopic
Apply complete! Resources: 1 added, 0 changed, 0 destroyed.
$ terraform state list
module.billing.helm_release.billing
module.billing.kubernetes_manifest.usage_topic[0]
$ terraform apply -auto-approve        # 二次 apply（幂等证明）
No changes. Your infrastructure matches the configuration.
```

数据连续性：接管过程中 `helm uninstall` 手动 release → 只删 sts/svc/secret/job（保留 PVC）→ TF 重建 PG 复用原 PVC → seed 返回 `created: false`（demo 租户存活）→ reconcile `ok: true`。

## W2-D1：滚动升级与 IaC 原生回滚（2026-12-29）

```text
升级（tfvars image_tag 0.1.0→0.1.1）：
  billing-65d6bdfd49-9dcxt  →  billing-95fbb47dd-llhck  image=ai-usage-billing:0.1.1
  deployment "billing" successfully rolled out
版本可观测：GET /healthz → {"status":"ok","service":"AI Usage Billing Platform","version":"0.1.1"}
回滚（terraform apply -var image_tag=0.1.0，IaC 路径=改代码即回滚，无手工 drift）：
  billing-75cb6887b-rqt58  image=ai-usage-billing:0.1.0   （新）
  billing-765cc98d5f-n4h2q  image=ai-usage-billing:0.1.1   （旧，终止中）
  ↑ 滚动窗口内双版本共存（surge 语义的直接证据）
回滚后再次 apply（tfvars 0.1.1）→ 前进回 0.1.1。
```

## W2-D5/D6：Kafka 用量串联端到端（2026-12-29）

链路：`scripts/kafka_produce_usage.py`（billing Pod 内，100 条）→ topic `billing-usage-events`（3 分区/RF=3/minISR=2，由 Terraform `kubernetes_manifest` 纳管）→ `app/usage_consumer.py`（Deployment，成功投递后才提交偏移）→ `/v1/usage/events` 幂等入账。

```text
consumer 日志：
  delivered 50 events: billed=50 duplicate=0 rejected=0 failed=0
  batch of 50 events delivered; committing offsets      （×2 批）
入账核对：count = 100；钱包 $200 → $199.3256298（GPU 秒精确扣费）
对账：ok=true，无 issues/warnings
```

**消费 lag 演练**（kill consumer → 制造积压 → 自动恢复 → 追平）：

```text
kill 后生产 60 条 → 分区 lag：20 / 19 / 21（合计 60，consumer 不在线）
deployment "billing-consumer" successfully rolled out（自愈重建）
45 秒后 lag：0 / 0 / 0（全部追平）；reconcile ok=true
```

## CI 首跑（GitHub Actions，2026-12-29）

```text
✓ Lint (ruff / helm / terraform)   16s     ✓ Demo flow    11s
✓ Tests (pytest + coverage)        22s     ✓ Kind cluster smoke  2m5s  ← CI 里真实装 Chart + 9 步冒烟
✗ Security scan                    —— trivy-action@0.28.0 已从 marketplace 消失
✓ Build & push image (GHCR)        34s     → 修复：合并 Dependabot 的 0.36.0 PR（其 CI 绿）
Dependabot 提 7 个升级 PR，CI 拦下 5 个不兼容项（build-push-action v7 / setup-helm v5 /
python 3.15-slim / setup-terraform v4 / login-action v4）——门禁价值直接演示。
branch protection：5 个必需检查 + 1 approve + 禁 force push（.github/branch-protection.json）
```

## 踩坑实录（环境与配置，面试"排障"素材）

| # | 现象 | 根因 | 修复 |
|---|---|---|---|
| 1 | `postgres:16-alpine` 拉取超时 | 默认加速源 `docker.1ms.run` 卡死（5 分钟零事件） | daocloud 直拉 + retag；WSL Docker 配 `registry-mirrors` |
| 2 | 新 Pod 全部卡 `ContainerCreating`：`failed to get sandbox image "rancher/mirrored-pause:3.6"` → `proxyconnect tcp: lookup host.k3d.internal: no such host` | **四层嵌套根因**：① 节点 env 固化 `HTTPS_PROXY=http://host.k3d.internal:18080`（建集群时的老中继端口）；② `host.k3d.internal` 不在节点 /etc/hosts；③ WSL 主机 ufw（INPUT DROP）拦容器网段→宿主端口；④ WSL 内 127.0.0.1:18080 被无关容器的 docker-proxy 占用 | `fix-node-proxy.sh` 四步修复：WSL 用户态中继（绑定网桥 IP 172.27.0.1:18080 → Windows 网关 Clash 7890，全程绕开 Windows 防火墙）+ 4 节点 hosts 补解析 + `wsl -u root` 放行 iptables INPUT（172.27.0.0/24→18080）+ 验证脚本 |
| 2b | 全节点 `DiskPressure` taint，一切调度被拒 | k3d 往 4 节点各复制一份镜像 + docker 宿主侧再存一份，磁盘 84-85% 触碰驱逐线（这也正是 kubelet image-GC 疯狂清镜像的元凶——症状在镜像、根因在磁盘） | `docker-disk-cleanup.sh`：删已导入节点的宿主副本 + `docker image prune --filter until=48h`（11月未用镜像 5.2GB）→ 74%；并 `fix-disable-image-gc.sh` 关闭节点镜像 GC（阈值 100%） |
| 3 | KafkaTopic 永不 READY（CLUSTER 列为空） | Strimzi 靠 `strimzi.io/cluster` 标签认领 topic，TF manifest 缺该标签 | 模块补 label（`fix(chart,iac)` commit） |
| 4 | `kubectl exec deploy/billing` 落进 consumer 容器（CLI 对账看到空 SQLite） | API Deployment **selector** 未收紧 `component: api`，与 consumer Deployment 的 selector 重叠（还可能互相收养 Pod 的生产隐患） | chart 0.2.1 selector 收紧（select 不可变 → 删 deploy 重建） |
| 5 | trivy-action 版本消失导致 CI 红 | marketplace tag 下架 | 合并 Dependabot 升级 PR |
| 6 | docker build 内 pip 失败 | WSL 为 **NAT 模式**（非笔记里的 mirrored），build 容器既到不了 PyPI 也到不了 127.0.0.1 代理 | 走 NAT 网关 IP 的 Clash（`--build-arg HTTPS_PROXY=http://172.31.32.1:7890`），实测四站点全通 |
| 7 | 监控 ns 卡 Terminating 19 分钟 | 失败安装留下的 finalizer | `replace --raw .../finalize` 移除 |
| 8 | k3d API server 读 kubelet 日志/执行 exec 走死代理 502 | 同坑 2 的代理链路 | `crictl` 经节点容器直读（`logs-consumer.sh`） |
| 9 | 节点写入配置"成功"但内容为空（registries.yaml/kubelet-arg 先后"未生效"） | `docker exec` 不带 `-i` 时 heredoc 不进 stdin，`cat >` 落成空文件 | 一律 `docker exec -i`；写入后必 cat 回显验证 |
| 10 | `wsl -u root` 下 kubectl 显示 kind 集群节点 | root 与普通用户的 ~/.kube/config 不同、current-context 不同 | 修 root 配置或始终用普通用户跑 kubectl；root 只用于 iptables/docker |

## W4：监控、告警与压测（2026-12-29）

### 监控栈（kube-prometheus-stack 62.3.0，Terraform 安装）

```text
monitoring ns 全部 Running：prometheus / alertmanager / grafana / operator /
kube-state-metrics / node-exporter×4
billing ns：ServiceMonitor(billing) + PrometheusRule(billing) 由 chart 0.2.2 下发
抓取目标：billing http://<pod>:8000/metrics → up
告警规则：7 条全部加载（ServiceUnavailable/HighErrorRate/HighLatency/Business4xx/
PodNotReady/ReconcileJobFailed/ConsumerLagHigh）
```

### 指标全链路（实测）

```text
POST /v1/usage/events（1 条） → /metrics: billing_usage_events_total{source="direct",status="billed"} 1.0
→ ServiceMonitor 抓取 → Prometheus TSDB: billed direct = 1
http_requests_total{handler="/v1/usage/events",method="POST",status="2xx"} 1.0 同步入库
```

### 告警生命周期（注入演练）

```text
注入：ServiceMonitor 端口 patch 为 wrong → target 消失
捕获：[pending] BillingServiceUnavailable → [firing] BillingServiceUnavailable（severity critical）
恢复：端口修正回 http（up 恢复路径已打通；operator 配置重载有延迟，resolved 未在 100s 窗口内截屏留档）
```

**三条深度洞察（演练中挖出的告警工程真问题）**：
1. `absent(up)` 有 **5 分钟 staleness 延迟**——endpoints 整体摘除后 ~7 分钟才 firing；快速不可达检测应走 `kube_endpoint` 或 `up==0` 路径（本演练正是用后者快速触发 pending→firing）。
2. **PG 停机 240s，API 就绪探针靠 SQLAlchemy 连接池扛住未连续失败**（up 仍=1）；DB 故障的可靠信号反而是 CronJob 失败——`billing-expire-reservations` Job 因 DB 拒连 `BackoffLimitExceeded`（KubeJobFailed 捕获）。
3. **helm/Terraform 感知不到带外修改**：手动 patch 的 ServiceMonitor 在 `terraform apply`（No changes）和 `helm upgrade --reuse-values` 后都未被拉回——这正是 GitOps 工具（ArgoCD self-heal）存在的理由；IaC 自愈的边界要向面试官讲清楚。

### 压测与 HPA（详见 docs/loadtest-report.md）

```text
50 并发 × 120s：2021 请求 / 0 错误 / 16.8 req/s / P95 7.3s（单租户钱包行锁串行化=设计内写热点）
HPA：cpu 58%→158%（阈值 30%）→ 副本 1→3 自动扩容，跨 3 节点分布
负载后对账 ok: true（零差异）
```

### 其他实测发现

- 本 k3d 环境的 NetworkPolicy **未强制执行**（deny-all 后抓取与跨 ns 流量照常）——flannel/k3s 内嵌策略控制器需单独验证，已在证据中如实标注。
- Alertmanager 占位 webhook（localhost:5001）触发 `AlertmanagerFailedToSendAlerts` firing——真实通知渠道接入前的预期现象。
- k3s 环境 `KubeSchedulerDown`/`AlertmanagerClusterCrashlooping` 为 kube-prometheus-stack 默认规则在 k3d 的已知误报（调度器指标端点与单副本 alertmanager "集群"语义不匹配）。

---


---

