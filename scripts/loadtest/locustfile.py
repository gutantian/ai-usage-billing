"""Locust 压测：计费服务核心链路（预授权/捕获 + 批量用量事件）。

用法（WSL 内，先 port-forward：kubectl -n billing port-forward svc/billing 8000:8000 &）：
    BASE_URL=http://127.0.0.1:8000 ADMIN_TOKEN=xxx \
    uv run locust -f scripts/loadtest/locustfile.py --headless -u 50 -r 5 -t 2m \
        --html data/loadtest-report.html

压测开始时自动用管理员 API 创建独立租户（slug 带 epoch，充值 $500，credit $100），
避免污染演示租户数据；结束后可对该租户跑 reconcile 验证一致性。
"""

from __future__ import annotations

import json
import os
import random
import time
import uuid

import requests
from locust import HttpUser, between, events, task

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
TENANT_KEY = os.getenv("TENANT_KEY", "")  # 可复用已有租户 key，跳过自动建租户
TENANT_ID = os.getenv("TENANT_ID", "")


@events.test_start.add_listener
def on_test_start(environment, **kwargs):
    """压测启动：创建独立租户并充值，供所有虚拟用户共用。"""
    global TENANT_KEY, TENANT_ID
    if TENANT_KEY and TENANT_ID:
        return
    if not ADMIN_TOKEN:
        raise RuntimeError("需要 ADMIN_TOKEN（或同时提供 TENANT_ID/TENANT_KEY）")
    slug = f"load-{int(time.time())}"
    resp = requests.post(
        f"{BASE_URL}/admin/v1/tenants",
        headers={"X-Admin-Token": ADMIN_TOKEN},
        json={"name": "Load Test", "slug": slug, "credit_limit_usd": "100.00"},
        timeout=15,
    )
    resp.raise_for_status()
    body = resp.json()
    TENANT_ID = body["tenant"]["id"]
    TENANT_KEY = body["raw_api_key"]
    recharge = requests.post(
        f"{BASE_URL}/admin/v1/tenants/{TENANT_ID}/wallet/recharge",
        headers={
            "X-Admin-Token": ADMIN_TOKEN,
            "Idempotency-Key": f"load-{slug}-topup",
        },
        json={"amount_usd": "500.00", "description": "locust load test credit"},
        timeout=15,
    )
    recharge.raise_for_status()
    print(f"[loadtest] tenant={slug} id={TENANT_ID} credited $500")


class BillingBase(HttpUser):
    wait_time = between(0.05, 0.3)

    def on_start(self):
        self.headers = {"Authorization": f"Bearer {TENANT_KEY}"}

    def _auth_headers(self, idem: str | None = None) -> dict:
        headers = dict(self.headers)
        if idem:
            headers["Idempotency-Key"] = idem
        return headers


class AuthorizeCaptureUser(BillingBase):
    """预授权 → 捕获（模拟网关调用链路）。"""

    weight = 3

    @task
    def authorize_capture(self):
        input_tokens = random.randint(200, 1000)
        max_out = random.randint(50, 200)
        resp = self.client.post(
            "/v1/billing/authorize",
            headers=self._auth_headers(idem=f"load-{uuid.uuid4()}"),
            json={
                "model": "gpt-4o-mini",
                "input_tokens": input_tokens,
                "max_output_tokens": max_out,
            },
            name="/v1/billing/authorize",
        )
        if resp.status_code != 200:
            return
        reservation = resp.json().get("reservation", resp.json())
        res_id = reservation.get("id")
        if not res_id:
            return
        self.client.post(
            f"/v1/billing/reservations/{res_id}/capture",
            headers=self.headers,
            json={
                "input_tokens": input_tokens,
                "output_tokens": random.randint(10, max_out),
                "event_id": f"load-cap-{uuid.uuid4()}",
            },
            name="/v1/billing/reservations/[id]/capture",
        )


class UsageEventsUser(BillingBase):
    """批量直接用量事件（含 GPU 秒）。"""

    weight = 1

    @task
    def usage_events(self):
        events_batch = [
            {
                "event_id": f"load-evt-{uuid.uuid4()}",
                "model": "llama-3.1-70b-gpu",
                "input_tokens": random.randint(100, 900),
                "output_tokens": random.randint(50, 300),
                "gpu_seconds": random.randint(5, 60),
            }
            for _ in range(random.randint(1, 5))
        ]
        self.client.post(
            "/v1/usage/events",
            headers=self.headers,
            data=json.dumps({"events": events_batch}),
            name="/v1/usage/events",
        )
