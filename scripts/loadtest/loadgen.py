#!/usr/bin/env python3
"""零依赖压测器（标准库实现，等价 scripts/loadtest/locustfile.py 的场景配比）。

WSL 受限环境（无 python3-venv/pip）下代替 locust 执行压测：
  预授权→捕获 = 75% 权重、批量 GPU 用量事件 = 25%；
输出 RPS / 延迟分位数(P50/P95/P99) / 错误率，并打印对账提示。

用法（WSL 内）：
  BASE_URL=http://127.0.0.1:8000 ADMIN_TOKEN=xxx \
  python3 /mnt/d/work_space/lot_flare/lab/jifei_project/scripts/loadtest/loadgen.py \
      --users 50 --duration 120
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
TOKENS: dict[str, str] = {"key": "", "id": ""}
LAT: list[float] = []
ERR = [0]
REQ = [0]
STOP = threading.Event()
_no = {"*": None}


def _req(method: str, path: str, body: dict | None = None, headers: dict | None = None) -> dict:
    url = BASE_URL + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    r.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({})  # 绕开环境代理
    )
    with opener.open(r, timeout=15) as resp:
        return json.loads(resp.read().decode())


def setup_tenant() -> None:
    slug = f"load-{int(time.time())}"
    resp = _req("POST", "/admin/v1/tenants",
                {"name": "Load Test", "slug": slug, "credit_limit_usd": "100.00"},
                {"X-Admin-Token": ADMIN_TOKEN})
    TOKENS["key"] = resp["raw_api_key"]
    TOKENS["id"] = resp["tenant"]["id"]
    _req("POST", f"/admin/v1/tenants/{TOKENS['id']}/wallet/recharge",
         {"amount_usd": "300.00", "description": "loadgen credit"},
         {"X-Admin-Token": ADMIN_TOKEN, "Idempotency-Key": f"load-{slug}-topup"})
    print(f"[loadgen] tenant={slug} credited $300")


def auth() -> dict:
    return {"Authorization": f"Bearer {TOKENS['key']}"}


def worker_authorize_capture() -> None:
    """75%：预授权 → 捕获。"""
    while not STOP.is_set():
        try:
            t0 = time.perf_counter()
            inp = random.randint(200, 1000)
            mx = random.randint(50, 200)
            r = _req("POST", "/v1/billing/authorize",
                     {"model": "gpt-4o-mini", "input_tokens": inp, "max_output_tokens": mx},
                     {**auth(), "Idempotency-Key": f"lg-{uuid.uuid4()}"})
            res = r.get("reservation", r)
            _req("POST", f"/v1/billing/reservations/{res['id']}/capture",
                 {"input_tokens": inp, "output_tokens": random.randint(10, mx),
                  "event_id": f"lg-cap-{uuid.uuid4()}"}, auth())
            LAT.append((time.perf_counter() - t0) * 1000)
            REQ[0] += 2
        except Exception:
            ERR[0] += 1


def worker_usage_events() -> None:
    """25%：批量 GPU 用量事件。"""
    while not STOP.is_set():
        try:
            t0 = time.perf_counter()
            events = [{
                "event_id": f"lg-evt-{uuid.uuid4()}",
                "model": "llama-3.1-70b-gpu",
                "input_tokens": random.randint(100, 900),
                "output_tokens": random.randint(50, 300),
                "gpu_seconds": random.randint(5, 60),
            } for _ in range(random.randint(1, 5))]
            _req("POST", "/v1/usage/events", {"events": events}, auth())
            LAT.append((time.perf_counter() - t0) * 1000)
            REQ[0] += 1
        except Exception:
            ERR[0] += 1
        time.sleep(0.02)


def pct(data: list[float], p: float) -> float:
    if not data:
        return 0.0
    data = sorted(data)
    return data[min(len(data) - 1, int(len(data) * p / 100))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=50)
    ap.add_argument("--duration", type=int, default=120)
    args = ap.parse_args()
    if not ADMIN_TOKEN:
        sys.exit("需要 ADMIN_TOKEN")

    setup_tenant()
    print(f"[loadgen] {args.users} workers, {args.duration}s …")
    threads = []
    for i in range(args.users):
        target = worker_authorize_capture if i % 4 != 3 else worker_usage_events
        t = threading.Thread(target=target, daemon=True)
        t.start()
        threads.append(t)
        time.sleep(1 / args.users)  # 每秒启动满员（等价 ramp-up）

    time.sleep(args.duration)
    STOP.set()
    time.sleep(1)

    total = REQ[0]
    print()
    print(f"requests   : {total}")
    print(f"errors     : {ERR[0]} ({ERR[0] * 100 / max(total, 1):.2f}%)")
    print(f"throughput : {total / args.duration:.1f} req/s")
    print(f"latency ms : avg {statistics.mean(LAT):.1f} | P50 {pct(LAT, 50):.1f} | "
          f"P95 {pct(LAT, 95):.1f} | P99 {pct(LAT, 99):.1f} | max {max(LAT):.1f}")
    print(f"samples    : {len(LAT)}（auth+capture 计 1 样本/往返）")
    print("[loadgen] 压测后请执行对账：kubectl -n billing exec deploy/billing -- python -m app.cli reconcile")


if __name__ == "__main__":
    main()
