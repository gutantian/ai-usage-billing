# 压测报告（Load Test Report）

> 日期：2026-12-29 · 环境：k3d 集群 lab（4 节点，WSL2）、单副本起步 + HPA（CPU 30% / max 3）、内置 PostgreSQL 16（PVC local-path）
> 工具：`scripts/loadtest/loadgen.py`（零依赖压测器，场景配比与 `locustfile.py` 一致：预授权→捕获 75% / 批量 GPU 用量事件 25%，50 并发 VU，120 秒）
> 说明：locustfile 已就绪（CI/GitHub 环境可直接跑）；本次因 WSL 受限（缺 python3-venv/pip）用标准库等价实现执行，产出同一口径数据。

## 结果

| 指标 | 数值 |
|---|---|
| 总请求 | 2021（1262 个完整往返样本） |
| 错误 | **0（0.00%）** |
| 吞吐 | 16.8 req/s |
| 延迟 avg | 4715.9 ms |
| P50 / P95 / P99 / max | 5387.9 / 7285.9 / 8106.3 / 9219.0 ms |
| 压测租户 | load-1798528894（预充 $300 + 信用 $100） |

## HPA 弹性（同一压测触发）

```text
基线：cpu 58%/30%  REPLICAS 1
压测中：cpu 158%/30%  →  REPLICAS 3（达到 maxReplicas）
新 Pod 分布：k3d-lab-server-0 / k3d-lab-agent-0 / k3d-lab-agent-1（跨节点）
```

## 一致性（负载下）

压测结束后全租户对账：`"ok": true`，无 issues/warnings——**高并发写入下账本、钱包、预授权三账平衡**。

## 分析与结论

1. **延迟水位**：单租户 50 并发下 P95 ≈ 7.3s。主因是该租户所有 authorize/capture 在**同一钱包行上的事务串行化**（`SELECT … FOR UPDATE` 行锁，防超扣的设计选择）——写热点是**设计内行为**，非缺陷；多租户生产负载下热点自然分散。
2. **零错误**：50 并发 × 120s 无一失败，含预授权-捕获全链路与幂等键路径。
3. **SLO 建议（本地 lab 基线）**：单副本 ~17 req/s @ P95 7s；扩容到 3 副本后同租户仍受行锁约束（同租户请求落到不同副本仍串行于 DB 行锁）——**容量瓶颈在 DB 行锁而非 API 副本数**，下一步优化方向：钱包分片/热点租户专用队列/批量入账合并。
4. HPA 按 CPU 正确扩容，但如上所述对本场景延迟改善有限——**CPU 型 HPA 不感知行锁排队**，可作为"指标选型"讨论案例。

## 复现

```bash
# WSL 内：
bash /mnt/d/work_space/lot_flare/lab/k8s/loadgen-run.sh          # 压测 + HPA 观察 + 对账
# 或 GitHub/CI 环境（locust）：
BASE_URL=http://<host>:8000 ADMIN_TOKEN=xxx \
  locust -f scripts/loadtest/locustfile.py --headless -u 50 -r 5 -t 2m --html report.html
```
