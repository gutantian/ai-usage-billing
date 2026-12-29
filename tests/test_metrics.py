"""Prometheus 指标端到端验证：/metrics 暴露、HTTP 层指标与计费自定义 Counter。

解析方式：直接对 /metrics 文本做正则 / 子串断言，不使用 prometheus_client 解析器。
计数器是进程级全局状态（跨用例累积），因此：
- 增量断言先读基线再对比 +1；
- 存在性断言只要求 series 出现（值 >= 1）。
"""

from __future__ import annotations

import re

USAGE_METRIC = "billing_usage_events_total"
RESERVATIONS_METRIC = "billing_reservations_total"


def _series_value(text: str, metric: str, **labels) -> float | None:
    """从 /metrics 文本中提取指定 series 的当前值；series 不存在返回 None。"""
    pattern = re.compile(
        r"^" + re.escape(metric) + r"\{([^}]*)\}\s+([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)\s*$",
        re.MULTILINE,
    )
    for match in pattern.finditer(text):
        label_body = match.group(1)
        if all(f'{key}="{value}"' in label_body for key, value in labels.items()):
            return float(match.group(2))
    return None


def test_billed_usage_event_counter_increments_by_one(client, make_tenant):
    t = make_tenant(name="Metrics Billed", recharge="0.001", threshold="0")
    baseline = _series_value(
        client.get("/metrics").text, USAGE_METRIC, source="direct", status="billed"
    )

    r = client.post(
        "/v1/usage/events",
        json={"events": [{"event_id": "metrics-billed-1", "model": "gpt-4o-mini", "input_tokens": 1000}]},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["billed"] == 1

    value = _series_value(
        client.get("/metrics").text, USAGE_METRIC, source="direct", status="billed"
    )
    assert value is not None
    assert value == (baseline or 0.0) + 1.0


def test_rejected_and_duplicate_usage_event_series(client, make_tenant):
    t = make_tenant(name="Metrics Edge", recharge="0.001", threshold="0")
    billed = {"events": [{"event_id": "metrics-edge-1", "model": "gpt-4o-mini", "input_tokens": 1000}]}
    r = client.post("/v1/usage/events", json=billed, headers=t["auth"])
    assert r.json()["summary"]["billed"] == 1
    # gpt-4o 1000 input = 2,500,000 nano > 剩余 850,000 -> rejected
    too_big = {"events": [{"event_id": "metrics-edge-2", "model": "gpt-4o", "input_tokens": 1000}]}
    r = client.post("/v1/usage/events", json=too_big, headers=t["auth"])
    assert r.json()["summary"]["rejected"] == 1
    # 重放已入账事件 -> duplicate
    r = client.post("/v1/usage/events", json=billed, headers=t["auth"])
    assert r.json()["summary"]["duplicate"] == 1

    text = client.get("/metrics").text
    rejected = _series_value(text, USAGE_METRIC, source="direct", status="rejected")
    duplicate = _series_value(text, USAGE_METRIC, source="direct", status="duplicate")
    assert rejected is not None and rejected >= 1.0
    assert duplicate is not None and duplicate >= 1.0


def test_reservation_flow_counters_after_authorize_capture(client, make_tenant):
    t = make_tenant(recharge="10")
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 100},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    res_id = r.json()["reservation"]["id"]

    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 1000, "output_tokens": 50, "event_id": "metrics-cap-1"},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    assert r.json()["reservation"]["status"] == "captured"

    text = client.get("/metrics").text
    held = _series_value(text, RESERVATIONS_METRIC, action="held")
    captured = _series_value(text, RESERVATIONS_METRIC, action="captured")
    assert held is not None and held >= 1.0
    assert captured is not None and captured >= 1.0
    # 捕获产生的用量事件按 reservation 来源计数
    billed_reserved = _series_value(text, USAGE_METRIC, source="reservation", status="billed")
    assert billed_reserved is not None and billed_reserved >= 1.0


def test_metrics_endpoint_exposes_http_and_custom_metrics(client):
    # 让 instrumentator 记录至少一个非排除请求（/metrics 自身已被排除）
    assert client.get("/").status_code == 200

    resp = client.get("/metrics")
    assert resp.status_code == 200
    text = resp.text
    # instrumentator 默认指标（名称经实际运行确认）
    assert "http_request_duration_seconds" in text
    assert "http_requests_total" in text
    # 自定义 Counter 家族已注册并随 /metrics 暴露
    assert "# TYPE billing_usage_events_total counter" in text
    assert "# TYPE billing_reservations_total counter" in text

    # 排除路径不进入 HTTP 指标
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    text = client.get("/metrics").text
    assert 'handler="/healthz"' not in text
    assert 'handler="/readyz"' not in text
