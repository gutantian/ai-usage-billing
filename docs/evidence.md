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
