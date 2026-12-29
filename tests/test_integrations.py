from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import mock_gateway
from app.main import app as billing_app
from integrations.litellm import billing_callback as cb
from integrations.litellm.billing_callback import BillingCallback, build_usage_event, replay_spool_file


# ---------------------------------------------------------------------------
# Mock gateway
# ---------------------------------------------------------------------------


@pytest.fixture
def gateway(monkeypatch, client):
    """Gateway TestClient routed to the in-process billing app."""

    def fake_billing_request(method, path, token, *, json_body=None, headers=None, timeout=10.0):
        hdrs = {"Authorization": f"Bearer {token}"}
        if headers:
            hdrs.update(headers)
        return client.request(method, path, json=json_body, headers=hdrs)

    monkeypatch.setattr(mock_gateway, "billing_request", fake_billing_request)
    return TestClient(mock_gateway.app)


def _chat(client, tenant, *, model="gpt-4o-mini", text="hello world", headers=None, **extra):
    hdrs = dict(tenant["auth"])
    if headers:
        hdrs.update(headers)
    return client.post(
        "/v1/chat/completions",
        json={
            "model": model,
            "messages": [{"role": "user", "content": text}],
            **extra,
        },
        headers=hdrs,
    )


def test_gateway_authorize_capture_flow(gateway, client, make_tenant):
    t = make_tenant(name="Gateway AI", recharge="10", threshold="0")
    r = _chat(gateway, t, model="gpt-4o-mini", text="x" * 400, max_tokens=100)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "gpt-4o-mini"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert "[mock:gpt-4o-mini]" in body["choices"][0]["message"]["content"]
    billing = body["billing"]
    prompt_tokens = body["usage"]["prompt_tokens"]
    completion_tokens = body["usage"]["completion_tokens"]
    expected = prompt_tokens * 150 + completion_tokens * 600
    assert billing["charged_nano"] == expected
    assert billing["idempotent_replay"] is False
    assert r.headers["X-Billing-Reservation-Id"] == billing["reservation_id"]
    assert r.headers["X-Billing-Charged-USD"] == body["billing"]["charged_usd"]

    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - expected
    assert bal["frozen_nano"] == 0
    res = client.get(f"/v1/billing/reservations/{billing['reservation_id']}", headers=t["auth"]).json()
    assert res["status"] == "captured"


def test_gateway_idempotent_retry(gateway, client, make_tenant):
    t = make_tenant(name="Gateway Idem AI", recharge="10", threshold="0")
    h = {"Idempotency-Key": "gw-idem-1"}
    r1 = _chat(gateway, t, headers=h, max_tokens=50)
    assert r1.status_code == 200, r1.text
    r2 = _chat(gateway, t, headers=h, max_tokens=50)
    assert r2.status_code == 200, r2.text
    b1, b2 = r1.json()["billing"], r2.json()["billing"]
    assert b1["reservation_id"] == b2["reservation_id"]
    assert b2["idempotent_replay"] is True
    charged = b1["charged_nano"]
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - charged
    # 只有一条用量事件
    usage = client.get("/v1/billing/usage", headers=t["auth"]).json()
    assert usage["count"] == 1


def test_gateway_insufficient_funds_returns_402(gateway, client, make_tenant):
    # gpt-4o: $2.50/1M input, $10/1M output；余额 0.001 USD，max_tokens=1000 估算 0.01 USD 超限
    t = make_tenant(name="Gateway Poor AI", recharge="0.001", threshold="0")
    r = _chat(gateway, t, model="gpt-4o", max_tokens=1000)
    assert r.status_code == 402, r.text
    body = r.json()
    assert body["error"]["code"] == "insufficient_funds"
    assert body["error"]["type"] == "insufficient_quota"
    assert body["error"]["details"]["required_nano"] > 0
    assert client.get("/v1/billing/balance", headers=t["auth"]).json()["frozen_nano"] == 0


def test_gateway_upstream_failure_releases_hold(gateway, client, make_tenant):
    t = make_tenant(name="Gateway Fail AI", recharge="10", threshold="0")
    r = _chat(gateway, t, headers={"X-Mock-Fail": "1"})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "upstream_failure"
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["frozen_nano"] == 0 and bal["balance_nano"] == 10_000_000_000
    items = client.get("/v1/billing/reservations", headers=t["auth"]).json()["items"]
    assert [x["status"] for x in items] == ["released"]


def test_gateway_requires_auth_and_validates(gateway):
    r = gateway.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    # 无消息被 422 拒绝
    r = gateway.post(
        "/v1/chat/completions",
        json={"model": "gpt-4o-mini", "messages": []},
        headers={"Authorization": "Bearer sk_bill_x"},
    )
    assert r.status_code == 422
    assert gateway.get("/healthz").json()["status"] == "ok"


# ---------------------------------------------------------------------------
# LiteLLM callback
# ---------------------------------------------------------------------------


class _Usage:
    prompt_tokens = 120
    completion_tokens = 30


class _Response:
    usage = _Usage()
    model = "gpt-4o-mini"


def _kwargs_no_gpu(**extra):
    return _kwargs(litellm_params={"metadata": {}}, **extra)


def _kwargs(**extra):
    data = {
        "model": "gpt-4o-mini",
        "litellm_call_id": "call-abc",
        "litellm_params": {"metadata": {"gpu_seconds": 5}},
        "custom_llm_provider": "openai",
    }
    data.update(extra)
    return data


def test_build_usage_event_from_response_object():
    ev = build_usage_event(_kwargs(), _Response())
    assert ev == {
        "event_id": "call-abc",
        "model": "gpt-4o-mini",
        "input_tokens": 120,
        "output_tokens": 30,
        "gpu_seconds": 5,
        "metadata": {"integration": "litellm", "provider": "openai"},
    }


def test_build_usage_event_from_dict_and_edge_cases():
    from datetime import datetime, timezone

    end = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    ev = build_usage_event(
        {"model": "m", "litellm_call_id": "c2", "endTime": end},
        {"usage": {"input_tokens": 7, "output_tokens": 3}},
    )
    assert ev["event_id"] == "c2" and ev["input_tokens"] == 7 and ev["output_tokens"] == 3
    assert ev["gpu_seconds"] == 0
    assert ev["occurred_at"] == "2026-01-02T03:04:05Z"

    # 无 usage / 零用量 / 缺模型 / 负数
    assert build_usage_event({"model": "m"}, {}) is None
    assert build_usage_event({"model": "m"}, {"usage": {}}) is None
    assert build_usage_event({"litellm_call_id": "x"}, {"usage": {"prompt_tokens": 1}}) is None
    assert build_usage_event(
        {"model": "m", "litellm_params": {"metadata": {"gpu_seconds": -1}}},
        {"usage": {"prompt_tokens": 1}},
    ) is None
    # 无 call_id 时自动生成
    ev = build_usage_event({"model": "m"}, {"usage": {"prompt_tokens": 2, "completion_tokens": 1}})
    assert ev["event_id"].startswith("litellm-")


def test_callback_posts_event_and_bills(client, make_tenant):
    t = make_tenant(name="LiteLLM AI", recharge="10", threshold="0")
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content.decode("utf-8")))
        assert request.headers["authorization"] == f"Bearer {t['key']}"
        resp = client.post(
            request.url.path,
            json=json.loads(request.content),
            headers={"Authorization": request.headers["authorization"]},
        )
        return httpx.Response(resp.status_code, json=resp.json())

    async def run():
        callback = BillingCallback(
            base_url="http://billing.test",
            api_key=t["key"],
            transport=httpx.MockTransport(handler),
        )
        try:
            return await callback.async_log_success_event(
                _kwargs(litellm_params={"metadata": {"gpu_seconds": 0}}), _Response()
            )
        finally:
            await callback.aclose()

    result = asyncio.run(run())
    assert result["summary"] == {"total": 1, "billed": 1, "duplicate": 0, "rejected": 0, "failed": 0}
    assert sent[0]["events"][0]["event_id"] == "call-abc"
    expected = 120 * 150 + 30 * 600
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - expected

    # 重放相同 event_id：duplicate，不重复扣费
    def handler2(request: httpx.Request) -> httpx.Response:
        resp = client.post(
            "/v1/usage/events",
            json={"events": [build_usage_event(_kwargs(), _Response())]},
            headers=t["auth"],
        )
        return httpx.Response(resp.status_code, json=resp.json())

    async def run_again():
        callback = BillingCallback(
            base_url="http://billing.test",
            api_key=t["key"],
            transport=httpx.MockTransport(handler2),
        )
        try:
            return await callback.async_log_success_event(_kwargs(), _Response())
        finally:
            await callback.aclose()

    again = asyncio.run(run_again())
    assert again["summary"]["duplicate"] == 1
    assert client.get("/v1/billing/balance", headers=t["auth"]).json()["balance_nano"] == 10_000_000_000 - expected


def test_callback_spools_on_network_failure_and_replays(client, make_tenant, tmp_path: Path):
    t = make_tenant(name="LiteLLM Spool AI", recharge="10", threshold="0")
    spool = tmp_path / "spool.jsonl"

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("billing down", request=request)

    async def run():
        callback = BillingCallback(
            base_url="http://billing.test",
            api_key=t["key"],
            spool_path=spool,
            transport=httpx.MockTransport(failing_handler),
        )
        try:
            return await callback.async_log_success_event(_kwargs_no_gpu(), _Response())
        finally:
            await callback.aclose()

    assert asyncio.run(run()) is None
    assert len(spool.read_text(encoding="utf-8").splitlines()) == 1
    # 未成功上报，余额未变
    assert client.get("/v1/billing/balance", headers=t["auth"]).json()["balance_nano"] == 10_000_000_000

    # 重放成功并清空 spool
    def replay_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        resp = client.post("/v1/usage/events", json=body, headers=t["auth"])
        return httpx.Response(resp.status_code, json=resp.json())

    stats = replay_spool_file(
        spool,
        "http://billing.test",
        t["key"],
        transport=httpx.MockTransport(replay_handler),
    )
    assert stats["lines"] == 1 and stats["delivered"] == 1 and stats["billed"] == 1
    assert stats["remaining"] == 0 and spool.read_text(encoding="utf-8") == ""
    expected = 120 * 150 + 30 * 600
    assert client.get("/v1/billing/balance", headers=t["auth"]).json()["balance_nano"] == 10_000_000_000 - expected
    # 已清空后再次重放为空操作
    assert replay_spool_file(spool, "http://x", "k")["lines"] == 0


def test_callback_spools_when_api_key_missing(tmp_path: Path):
    spool = tmp_path / "spool.jsonl"
    callback = BillingCallback(base_url="http://billing.test", api_key="", spool_path=spool)
    result = asyncio.run(callback.async_log_success_event(_kwargs(), _Response()))
    assert result is None
    assert spool.exists() and len(spool.read_text(encoding="utf-8").splitlines()) == 1
    asyncio.run(callback.aclose())


def test_callback_ignores_empty_usage_when_no_api_key(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("BILLING_API_KEY", raising=False)
    callback = BillingCallback(base_url="http://billing.test", spool_path=tmp_path / "spool.jsonl")
    assert asyncio.run(callback.async_log_success_event({"model": "m"}, {})) is None
    assert not (tmp_path / "spool.jsonl").exists()
    asyncio.run(callback.aclose())


def test_callback_server_4xx_not_spooled(client, make_tenant, tmp_path: Path):
    t = make_tenant(name="LiteLLM 4xx AI", recharge="10", threshold="0")
    spool = tmp_path / "spool.jsonl"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})

    async def run():
        callback = BillingCallback(
            base_url="http://billing.test",
            api_key="wrong-key",
            spool_path=spool,
            transport=httpx.MockTransport(handler),
        )
        try:
            return await callback.async_log_success_event(_kwargs(), _Response())
        finally:
            await callback.aclose()

    assert asyncio.run(run()) is None
    # 鉴权错误等确定性 4xx 不写 spool（重试无意义）
    assert not spool.exists()

    # 429 会进入 spool
    async def run_429():
        callback = BillingCallback(
            base_url="http://billing.test",
            api_key=t["key"],
            spool_path=spool,
            transport=httpx.MockTransport(lambda req: httpx.Response(429, json={})),
        )
        try:
            return await callback.async_log_success_event(_kwargs_no_gpu(), _Response())
        finally:
            await callback.aclose()

    assert asyncio.run(run_429()) is None
    assert len(spool.read_text(encoding="utf-8").splitlines()) == 1


def test_spool_replay_keeps_failed_lines(tmp_path: Path):
    spool = tmp_path / "spool.jsonl"
    good = {"event_id": "good-1", "model": "gpt-4o-mini", "input_tokens": 10}
    bad = {"event_id": "bad-1", "model": "x", "input_tokens": 10}
    spool.write_text(
        "\n".join([json.dumps(good), "not-json", json.dumps(bad)]) + "\n", encoding="utf-8"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        batch = json.loads(request.content)
        if any(e["event_id"] == "bad-1" for e in batch["events"]):
            return httpx.Response(503, json={"error": {"code": "unavailable"}})
        return httpx.Response(
            200,
            json={
                "results": [{"event": {"status": "billed"}, "duplicate": False}],
                "summary": {"total": 1, "billed": 1, "duplicate": 0, "rejected": 0, "failed": 0},
            },
        )

    # batch_size=1：good 成功移除，bad 503 保留，非法行丢弃
    stats = replay_spool_file(
        spool, "http://billing.test", "k", batch_size=1, transport=httpx.MockTransport(handler)
    )
    assert stats["lines"] == 3 and stats["invalid_lines"] == 1
    assert stats["delivered"] == 1 and stats["billed"] == 1 and stats["remaining"] == 1
    remaining = [json.loads(line) for line in spool.read_text(encoding="utf-8").splitlines() if line]
    assert [e["event_id"] for e in remaining] == ["bad-1"]


def test_replay_spool_requires_api_key(tmp_path: Path):
    spool = tmp_path / "spool.jsonl"
    spool.write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        replay_spool_file(spool, "http://billing.test", None)
    # 文件不存在时返回零统计（不要求 key）
    assert replay_spool_file(tmp_path / "missing.jsonl", "http://x", None)["lines"] == 0
