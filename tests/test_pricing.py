from __future__ import annotations

from .conftest import ADMIN_HEADERS


def _bill_event(client, tenant, event_id="e1", **usage):
    r = client.post(
        "/v1/usage/events",
        json={"events": [{"event_id": event_id, "model": usage.pop("model", "gpt-4o-mini"), **usage}]},
        headers=tenant["auth"],
    )
    assert r.status_code == 200, r.text
    return r.json()["results"][0]["event"]


def test_token_pricing_exact(client, make_tenant):
    t = make_tenant(recharge="10")
    # gpt-4o-mini: input $0.15/1M (150 nano/token), output $0.60/1M (600 nano/token)
    ev = _bill_event(client, t, event_id="tok-1", input_tokens=12345, output_tokens=678)
    assert ev["status"] == "billed"
    expected = 12345 * 150 + 678 * 600  # 2,258,550 nano
    assert ev["amount_nano"] == 2_258_550 == expected
    assert ev["amount_usd"] == "0.00225855"
    assert ev["price_book_version"] == 1
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - expected

    # 1 token 也精确计费，不四舍五入为 0
    ev = _bill_event(client, t, event_id="tok-2", input_tokens=1)
    assert ev["amount_nano"] == 150

    # gpt-4o: input $2.50/1M (2500/token), output $10/1M (10000/token)
    ev = _bill_event(client, t, event_id="tok-3", model="gpt-4o", input_tokens=1000, output_tokens=100)
    assert ev["amount_nano"] == 1000 * 2500 + 100 * 10_000


def test_gpu_seconds_pricing_rounds_up(client, make_tenant):
    t = make_tenant(recharge="10")
    # llama-3.1-70b-gpu: gpu $0.50/hour = 500_000_000 nano / 3600s
    ev = _bill_event(client, t, event_id="gpu-1", model="llama-3.1-70b-gpu", gpu_seconds=37)
    assert ev["status"] == "billed"
    assert ev["amount_nano"] == -(-37 * 500_000_000 // 3600) == 5_138_889

    # 纯 GPU 模型 gpu-a100-80g: $2.00/hour
    ev = _bill_event(client, t, event_id="gpu-2", model="gpu-a100-80g", gpu_seconds=60)
    assert ev["amount_nano"] == -(-60 * 2_000_000_000 // 3600) == 33_333_334


def test_multi_meter_event_and_ledger_lines(client, make_tenant):
    t = make_tenant(recharge="10")
    ev = _bill_event(
        client,
        t,
        event_id="multi-1",
        model="llama-3.1-70b-gpu",
        input_tokens=900,
        output_tokens=260,
        gpu_seconds=42,
    )
    expected = 900 * 200 + 260 * 600 + (-(-42 * 500_000_000 // 3600))
    assert ev["status"] == "billed"
    assert ev["amount_nano"] == expected
    ledger = client.get("/v1/billing/ledger?entry_type=usage", headers=t["auth"]).json()["items"]
    assert len(ledger) == 1
    entry = ledger[0]
    assert entry["amount_nano"] == -expected
    assert entry["reference_type"] == "usage_event"
    lines = entry["metadata"]["lines"]
    assert {line["meter"] for line in lines} == {"input_tokens", "output_tokens", "gpu_seconds"}
    assert sum(line["amount_nano"] for line in lines) == expected
    assert entry["balance_after_nano"] == 10_000_000_000 - expected


def test_unpriced_model_and_missing_meter(client, make_tenant):
    t = make_tenant(recharge="10")
    ev = _bill_event(client, t, event_id="unknown-1", model="does-not-exist", input_tokens=10)
    assert ev["status"] == "failed" and ev["error"] == "model_not_priced" and ev["amount_nano"] == 0
    # 模型已定价但该 meter 未定价（embedding 只定价 input_tokens）
    ev = _bill_event(
        client, t, event_id="embed-bad", model="text-embedding-3-small", input_tokens=10, output_tokens=5
    )
    assert ev["status"] == "failed" and ev["error"] == "meter_not_priced"
    # 只传已定价的 meter 正常计费：$0.02/1M = 20 nano/token
    ev = _bill_event(client, t, event_id="embed-ok", model="text-embedding-3-small", input_tokens=100)
    assert ev["status"] == "billed" and ev["amount_nano"] == 2000
    # 失败事件不产生账本分录、不扣款
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - 2000
    ledger = client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]
    assert len(ledger) == 2  # 充值 + 成功事件


def test_price_book_versioning_and_snapshot(client, make_tenant):
    t = make_tenant(recharge="10")
    # v1 下预授权：1000 input * 150 + 100 output * 600 = 210,000
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 100},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    res = r.json()["reservation"]
    assert res["price_book_version"] == 1 and res["amount_nano"] == 210_000

    # 创建 v2 并调价：gpt-4o-mini input $1.00/1M, output $2.00/1M；新增模型 new-model
    v2_payload = {
        "name": "v2 price book",
        "note": "price increase",
        "items": [
            {"model": "gpt-4o-mini", "meter": "input_tokens", "unit_quantity": 1_000_000, "price_usd": "1.00"},
            {"model": "gpt-4o-mini", "meter": "output_tokens", "unit_quantity": 1_000_000, "price_usd": "2.00"},
            {"model": "new-model", "meter": "input_tokens", "unit_quantity": 1_000_000, "price_usd": "0.50"},
        ],
    }
    r = client.post("/admin/v1/price-books", json=v2_payload, headers=ADMIN_HEADERS)
    assert r.status_code == 201, r.text
    v2 = r.json()
    assert v2["version"] == 2 and v2["status"] == "draft"
    v1_id = next(
        b["id"]
        for b in client.get("/admin/v1/price-books", headers=ADMIN_HEADERS).json()["items"]
        if b["version"] == 1
    )

    # 激活前仍按 v1 计价；new-model 尚未定价
    ev = _bill_event(client, t, event_id="before-v2", input_tokens=1000, output_tokens=100)
    assert ev["price_book_version"] == 1 and ev["amount_nano"] == 210_000
    ev = _bill_event(client, t, event_id="new-before", model="new-model", input_tokens=100)
    assert ev["status"] == "failed" and ev["error"] == "model_not_priced"

    # 激活 v2
    r = client.post(f"/admin/v1/price-books/{v2['id']}/activate", headers=ADMIN_HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "active"
    books = {b["version"]: b for b in client.get("/admin/v1/price-books", headers=ADMIN_HEADERS).json()["items"]}
    assert books[1]["status"] == "archived" and books[2]["status"] == "active"
    # 重复激活 active 版本幂等；已归档版本不可再次激活
    assert client.post(f"/admin/v1/price-books/{v2['id']}/activate", headers=ADMIN_HEADERS).status_code == 200
    r = client.post(f"/admin/v1/price-books/{v1_id}/activate", headers=ADMIN_HEADERS)
    assert r.status_code == 409 and r.json()["error"]["code"] == "price_book_not_draft"

    # 新事件按 v2：1000*1000 + 100*2000 = 1,200,000
    ev = _bill_event(client, t, event_id="after-v2", input_tokens=1000, output_tokens=100)
    assert ev["price_book_version"] == 2 and ev["amount_nano"] == 1_200_000
    ev = _bill_event(client, t, event_id="new-after", model="new-model", input_tokens=100)
    assert ev["status"] == "billed" and ev["amount_nano"] == 50_000

    # 激活前创建的预授权（v1）在激活后捕获仍按 v1 价目表结算
    r = client.post(
        f"/v1/billing/reservations/{res['id']}/capture",
        json={"input_tokens": 1000, "output_tokens": 100},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    usage = r.json()["usage"]
    assert usage["amount_nano"] == 210_000 and usage["price_book_version"] == 1
    # 租户可见当前有效价目表
    prices = client.get("/v1/billing/prices", headers=t["auth"]).json()
    assert prices["version"] == 2
    assert any(i["model"] == "new-model" for i in prices["items"])


def test_price_book_validation(client, pricebook):
    bad_cases = [
        # 重复 (model, meter)
        {
            "name": "dup",
            "items": [
                {"model": "m", "meter": "input_tokens", "unit_quantity": 1_000_000, "price_usd": "0.1"},
                {"model": "m", "meter": "input_tokens", "unit_quantity": 1_000_000, "price_usd": "0.2"},
            ],
        },
        # 非法 meter
        {"name": "bad-meter", "items": [{"model": "m", "meter": "requests", "unit_quantity": 1, "price_usd": "0.1"}]},
        # 超过 9 位小数
        {"name": "precision", "items": [{"model": "m", "meter": "input_tokens", "unit_quantity": 1, "price_usd": "0.0000000001"}]},
        # 空 items
        {"name": "empty", "items": []},
        # 负数价格
        {"name": "negative", "items": [{"model": "m", "meter": "input_tokens", "unit_quantity": 1000, "price_usd": "-1"}]},
    ]
    for payload in bad_cases:
        r = client.post("/admin/v1/price-books", json=payload, headers=ADMIN_HEADERS)
        assert r.status_code == 422, (payload, r.text)
        assert r.json()["error"]["code"] == "validation_error"
    # 非法 unit_quantity
    r = client.post(
        "/admin/v1/price-books",
        json={"name": "zero-qty", "items": [{"model": "m", "meter": "input_tokens", "unit_quantity": 0, "price_usd": "1"}]},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 422


def test_authorize_estimates_with_defaults(client, make_tenant):
    t = make_tenant(recharge="10")

    def hold(**body):
        r = client.post("/v1/billing/authorize", json=body, headers=t["auth"])
        assert r.status_code == 200, r.text
        return r.json()["reservation"]

    # 未指定 max_output_tokens：使用默认 1024
    res = hold(model="gpt-4o-mini", input_tokens=1000)
    assert res["max_output_tokens"] == 1024
    assert res["amount_nano"] == 1000 * 150 + 1024 * 600 == 764_400
    assert res["estimated_input_tokens"] == 1000

    # 显式 max_output_tokens=0 表示不预估输出
    res = hold(model="gpt-4o-mini", input_tokens=1000, max_output_tokens=0)
    assert res["amount_nano"] == 150_000 and res["max_output_tokens"] == 0

    # 纯 GPU 模型未指定 gpu_seconds：使用默认 60 秒
    res = hold(model="gpu-a100-80g")
    assert res["estimated_gpu_seconds"] == 60
    assert res["amount_nano"] == -(-60 * 2_000_000_000 // 3600)

    # 未定价模型
    r = client.post("/v1/billing/authorize", json={"model": "nope"}, headers=t["auth"])
    assert r.status_code == 422 and r.json()["error"]["code"] == "model_not_priced"
    # 非法 ttl / 负 token
    assert client.post("/v1/billing/authorize", json={"model": "gpt-4o-mini", "input_tokens": -1}, headers=t["auth"]).status_code == 422
    assert client.post("/v1/billing/authorize", json={"model": "gpt-4o-mini", "ttl_seconds": 0}, headers=t["auth"]).status_code == 422


def test_no_active_price_book(client):
    r = client.post("/admin/v1/tenants", json={"name": "NoBook"}, headers=ADMIN_HEADERS)
    assert r.status_code == 201
    data = r.json()
    tid = data["tenant"]["id"]
    auth = {"Authorization": f"Bearer {data['raw_api_key']}"}
    client.post(
        f"/admin/v1/tenants/{tid}/wallet/recharge",
        json={"amount_usd": "10"},
        headers=ADMIN_HEADERS,
    )
    r = client.post("/v1/billing/authorize", json={"model": "gpt-4o-mini"}, headers=auth)
    assert r.status_code == 503 and r.json()["error"]["code"] == "no_active_price_book"
    r = client.post(
        "/v1/usage/events",
        json={"events": [{"event_id": "e1", "model": "gpt-4o-mini", "input_tokens": 10}]},
        headers=auth,
    )
    assert r.status_code == 200
    ev = r.json()["results"][0]["event"]
    assert ev["status"] == "failed" and ev["error"] == "no_active_price_book"
