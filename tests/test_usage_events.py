from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .conftest import ADMIN_HEADERS


def _post_events(client, tenant, events):
    r = client.post("/v1/usage/events", json={"events": events}, headers=tenant["auth"])
    return r


def _event(**overrides):
    data = {"event_id": "e1", "model": "gpt-4o-mini", "input_tokens": 1000, "output_tokens": 0}
    data.update(overrides)
    return data


def test_batch_mixed_results_and_summary(client, make_tenant):
    t = make_tenant(name="Batch AI", recharge="0.001", threshold="0")  # 1,000,000 nano
    r = _post_events(
        client,
        t,
        [
            _event(event_id="e1", input_tokens=1000, output_tokens=0),  # 150,000 nano -> billed
            _event(event_id="e1", input_tokens=1000, output_tokens=0),  # duplicate in same batch
            {"event_id": "e-big", "model": "gpt-4o", "input_tokens": 1000},  # 2,500,000 > available -> rejected
            {"event_id": "e-unknown", "model": "ghost-model", "input_tokens": 10},  # failed
        ],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"] == {"total": 4, "billed": 1, "duplicate": 1, "rejected": 1, "failed": 1}
    results = body["results"]
    assert results[0]["event"]["status"] == "billed" and results[0]["duplicate"] is False
    assert results[0]["event"]["amount_nano"] == 150_000
    assert results[1]["duplicate"] is True and results[1]["event"]["id"] == results[0]["event"]["id"]
    assert results[2]["event"]["status"] == "rejected"
    assert results[2]["event"]["error"] == "insufficient_funds"
    assert results[2]["event"]["amount_nano"] == 2_500_000
    assert results[2]["event"]["ledger_entry_id"] is None
    assert results[3]["event"]["status"] == "failed" and results[3]["event"]["error"] == "model_not_priced"

    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 1_000_000 - 150_000 == 850_000
    ledger = client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]
    assert [e["entry_type"] for e in reversed(ledger)] == ["topup", "usage"]
    usage = client.get("/v1/billing/usage", headers=t["auth"]).json()["items"]
    assert len(usage) == 3  # duplicate 不新增事件行
    by_id = {e["event_id"]: e for e in usage}
    assert by_id["e1"]["status"] == "billed"
    assert by_id["e-big"]["status"] == "rejected"
    assert by_id["e-unknown"]["status"] == "failed"
    # 余额不足告警已记录
    alerts = client.get(f"/v1/billing/alerts?status=open", headers=t["auth"]).json()["items"]
    assert len(alerts) == 1 and alerts[0]["type"] == "insufficient_funds"
    assert alerts[0]["metadata"]["required_nano"] == 2_500_000


def test_rejected_event_retry_after_recharge(client, make_tenant):
    t = make_tenant(name="Retry AI", recharge="0.00015", threshold="0")  # 150,000 nano
    body = {"event_id": "retry-1", "model": "gpt-4o", "input_tokens": 100}
    r = _post_events(client, t, [body])
    assert r.status_code == 200
    ev = r.json()["results"][0]["event"]
    assert ev["status"] == "rejected" and ev["error"] == "insufficient_funds"
    assert ev["amount_nano"] == 250_000  # 100 * 2500
    assert client.get("/v1/billing/ledger", headers=t["auth"]).json()["count"] == 1
    alerts = client.get("/v1/billing/alerts?status=open", headers=t["auth"]).json()["items"]
    assert len(alerts) == 1

    # 充值后告警自动恢复，重新提交同一 event_id 完成补扣
    r = client.post(
        f"/admin/v1/tenants/{t['id']}/wallet/recharge",
        json={"amount_usd": "0.001"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200
    assert client.get("/v1/billing/alerts?status=open", headers=t["auth"]).json()["items"] == []

    r = _post_events(client, t, [body])
    assert r.status_code == 200
    result = r.json()["results"][0]
    assert result["duplicate"] is False
    ev2 = result["event"]
    assert ev2["status"] == "billed" and ev2["error"] is None
    assert ev2["id"] == ev["id"]  # 复用原事件行
    assert ev2["amount_nano"] == 250_000 and ev2["ledger_entry_id"]
    assert r.json()["summary"] == {"total": 1, "billed": 1, "duplicate": 0, "rejected": 0, "failed": 0}

    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 150_000 + 1_000_000 - 250_000 == 900_000
    usage = client.get("/v1/billing/usage", headers=t["auth"]).json()["items"]
    assert len(usage) == 1 and usage[0]["event_id"] == "retry-1"
    ledger = client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]
    assert [e["entry_type"] for e in reversed(ledger)] == ["topup", "topup", "usage"]

    # 已 billed 后再次提交：幂等重放，不再扣款
    r = _post_events(client, t, [body])
    assert r.json()["summary"]["duplicate"] == 1
    assert r.json()["results"][0]["duplicate"] is True
    assert client.get("/v1/billing/balance", headers=t["auth"]).json()["balance_nano"] == 900_000


def test_failed_event_retry_after_new_pricebook(client, make_tenant):
    t = make_tenant(name="NewModel AI", recharge="10")
    body = {"event_id": "mystery-1", "model": "mystery-model", "input_tokens": 1000}
    r = _post_events(client, t, [body])
    ev = r.json()["results"][0]["event"]
    assert ev["status"] == "failed" and ev["error"] == "model_not_priced"

    # 新增价目表并激活：mystery-model input $1.00 / 1M
    r = client.post(
        "/admin/v1/price-books",
        json={
            "name": "Add mystery model",
            "items": [
                {"model": "mystery-model", "meter": "input_tokens", "unit_quantity": 1_000_000, "price_usd": "1.00"}
            ],
        },
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 201
    pb = r.json()
    assert client.post(f"/admin/v1/price-books/{pb['id']}/activate", headers=ADMIN_HEADERS).status_code == 200

    r = _post_events(client, t, [body])
    ev2 = r.json()["results"][0]["event"]
    assert ev2["status"] == "billed" and ev2["id"] == ev["id"]
    assert ev2["amount_nano"] == 1_000_000 and ev2["price_book_version"] == 2
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - 1_000_000


def test_duplicate_billed_event_keeps_original(client, make_tenant):
    t = make_tenant(name="Dup AI", recharge="10")
    r = _post_events(client, t, [_event(event_id="dup-1", input_tokens=1000, output_tokens=0)])
    first = r.json()["results"][0]["event"]
    assert first["amount_nano"] == 150_000
    # 相同 event_id 但不同数量再次提交：原事件不被覆盖、不重新计费
    r = _post_events(client, t, [_event(event_id="dup-1", input_tokens=999999, output_tokens=123)])
    result = r.json()["results"][0]
    assert result["duplicate"] is True
    assert result["event"]["input_tokens"] == 1000 and result["event"]["output_tokens"] == 0
    assert result["event"]["amount_nano"] == 150_000
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - 150_000
    assert client.get("/v1/billing/ledger?entry_type=usage", headers=t["auth"]).json()["count"] == 1


def test_reserved_usage_event_flow_and_conflicts(client, make_tenant):
    t = make_tenant(name="Reserved AI", recharge="10")

    def authorize(**body):
        r = client.post(
            "/v1/billing/authorize",
            json={"model": "gpt-4o-mini", **body},
            headers=t["auth"],
        )
        assert r.status_code == 200, r.text
        return r.json()["reservation"]

    # 1) 正常：预留 -> 用量事件带 reservation_id 捕获
    res1 = authorize(input_tokens=1000, max_output_tokens=100)
    r = _post_events(
        client,
        t,
        [
            {
                "event_id": "res-use-1",
                "model": "gpt-4o-mini",
                "input_tokens": 1000,
                "output_tokens": 50,
                "reservation_id": res1["id"],
                "metadata": {"via": "litellm"},
            }
        ],
    )
    assert r.status_code == 200, r.text
    result = r.json()["results"][0]
    ev = result["event"]
    actual = 1000 * 150 + 50 * 600  # 180,000
    assert result["duplicate"] is False
    assert ev["status"] == "billed" and ev["source"] == "api"
    assert ev["reservation_id"] == res1["id"] and ev["amount_nano"] == actual
    assert ev["metadata"] == {"via": "litellm"}
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["frozen_nano"] == 0 and bal["balance_nano"] == 10_000_000_000 - actual
    res = client.get(f"/v1/billing/reservations/{res1['id']}", headers=t["auth"]).json()
    assert res["status"] == "captured" and res["actual_amount_nano"] == actual
    # 相同事件重放
    r = _post_events(client, t, [{"event_id": "res-use-1", "model": "gpt-4o-mini", "input_tokens": 1000, "output_tokens": 50, "reservation_id": res1["id"]}])
    assert r.json()["results"][0]["duplicate"] is True
    # 同一预授权用新事件再次捕获 -> 失败事件
    r = _post_events(client, t, [{"event_id": "res-use-2", "model": "gpt-4o-mini", "input_tokens": 10, "reservation_id": res1["id"]}])
    ev2 = r.json()["results"][0]["event"]
    assert ev2["status"] == "failed" and ev2["error"] == "reservation_already_captured"

    # 2) 模型不匹配：失败事件，不扣款，预授权仍 held；随后正确事件可捕获
    res2 = authorize(input_tokens=100, max_output_tokens=10)
    r = _post_events(
        client,
        t,
        [{"event_id": "res-mismatch", "model": "gpt-4o", "input_tokens": 100, "reservation_id": res2["id"]}],
    )
    ev3 = r.json()["results"][0]["event"]
    assert ev3["status"] == "failed" and ev3["error"] == "model_mismatch"
    assert ev3["amount_nano"] == 0
    assert client.get(f"/v1/billing/reservations/{res2['id']}", headers=t["auth"]).json()["status"] == "held"
    r = _post_events(
        client,
        t,
        [{"event_id": "res-ok", "model": "gpt-4o-mini", "input_tokens": 100, "output_tokens": 10, "reservation_id": res2["id"]}],
    )
    ev4 = r.json()["results"][0]["event"]
    assert ev4["status"] == "billed" and ev4["amount_nano"] == 100 * 150 + 10 * 600 == 21_000
    assert client.get(f"/v1/billing/reservations/{res2['id']}", headers=t["auth"]).json()["status"] == "captured"

    # 3) 已释放的预授权：失败事件
    res3 = authorize(input_tokens=100, max_output_tokens=10)
    client.post(f"/v1/billing/reservations/{res3['id']}/release", headers=t["auth"])
    r = _post_events(
        client,
        t,
        [{"event_id": "res-released", "model": "gpt-4o-mini", "input_tokens": 10, "reservation_id": res3["id"]}],
    )
    ev5 = r.json()["results"][0]["event"]
    assert ev5["status"] == "failed" and ev5["error"] == "reservation_released"

    # 4) 不存在的预授权
    r = _post_events(
        client,
        t,
        [{"event_id": "res-missing", "model": "gpt-4o-mini", "input_tokens": 10, "reservation_id": "res_missing"}],
    )
    ev6 = r.json()["results"][0]["event"]
    assert ev6["status"] == "failed" and ev6["error"] == "reservation_not_found"

    # 最终余额 = 10000 - (res1 + res2) 两次实际费用，预授权冻结全部释放
    final = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert final["balance_nano"] == 10_000_000_000 - (180_000 + 21_000)
    assert final["frozen_nano"] == 0


def test_reserved_usage_event_after_expiry(client, make_tenant):
    t = make_tenant(name="Expired AI", recharge="10")
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 100, "ttl_seconds": 1},
        headers=t["auth"],
    )
    res_id = r.json()["reservation"]["id"]
    import time

    time.sleep(1.1)
    # 过期后到达的用量事件仍按预留时价目表计费
    r = _post_events(
        client,
        t,
        [{"event_id": "late-event", "model": "gpt-4o-mini", "input_tokens": 1000, "output_tokens": 50, "reservation_id": res_id}],
    )
    ev = r.json()["results"][0]["event"]
    assert ev["status"] == "billed" and ev["amount_nano"] == 180_000
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["frozen_nano"] == 0 and bal["balance_nano"] == 10_000_000_000 - 180_000
    assert client.get(f"/v1/billing/reservations/{res_id}", headers=t["auth"]).json()["status"] == "captured"


def test_event_id_namespace_is_per_tenant(client, make_tenant):
    a = make_tenant(name="NS A", recharge="10")
    b = make_tenant(name="NS B", recharge="10")
    body = [{"event_id": "shared-event", "model": "gpt-4o-mini", "input_tokens": 100}]
    ra = _post_events(client, a, body)
    rb = _post_events(client, b, body)
    assert ra.json()["results"][0]["event"]["status"] == "billed"
    assert rb.json()["results"][0]["duplicate"] is False
    assert rb.json()["results"][0]["event"]["status"] == "billed"
    for t in (a, b):
        assert client.get("/v1/billing/balance", headers=t["auth"]).json()["balance_nano"] == 10_000_000_000 - 15_000
        assert client.get("/v1/billing/usage", headers=t["auth"]).json()["count"] == 1


def test_event_validation_is_all_or_nothing(client, make_tenant):
    t = make_tenant(recharge="10")
    bad_batches = [
        [],  # events 为空
        [_event(event_id="", input_tokens=10)],
        [{"event_id": "x", "model": "gpt-4o-mini", "input_tokens": 0, "output_tokens": 0, "gpu_seconds": 0}],
        [{"event_id": "x", "model": "gpt-4o-mini", "input_tokens": -5}],
        [{"event_id": "x", "model": "gpt-4o-mini", "input_tokens": 10, "unexpected": 1}],
        [{"event_id": "x", "model": "gpt-4o-mini"}],  # 缺少用量
    ]
    for events in bad_batches:
        r = _post_events(client, t, events)
        assert r.status_code == 422, (events, r.text)
        assert r.json()["error"]["code"] == "validation_error"
    # 批内任一事件非法 -> 整批拒绝，第一条也不入账
    r = _post_events(client, t, [_event(event_id="valid-first", input_tokens=100), {"event_id": "bad", "model": "x"}])
    assert r.status_code == 422
    assert client.get("/v1/billing/usage", headers=t["auth"]).json()["items"] == []
    assert client.get("/v1/billing/balance", headers=t["auth"]).json()["balance_nano"] == 10_000_000_000


def test_usage_filters_statement_and_time_range(client, make_tenant):
    t = make_tenant(name="Statement AI", recharge="100")
    now = datetime.now(timezone.utc)
    old_time = (now - timedelta(days=10)).isoformat()
    r = _post_events(
        client,
        t,
        [
            {"event_id": "old-1", "model": "gpt-4o-mini", "input_tokens": 1000, "occurred_at": old_time},
            {"event_id": "now-1", "model": "gpt-4o", "input_tokens": 1000, "output_tokens": 100, "occurred_at": now.isoformat()},
        ],
    )
    assert r.status_code == 200, r.text
    assert [x["event"]["status"] for x in r.json()["results"]] == ["billed", "billed"]
    old_cost = 150_000
    now_cost = 1000 * 2500 + 100 * 10_000  # 3,500,000
    total = old_cost + now_cost

    # 过滤
    assert client.get("/v1/billing/usage?model=gpt-4o", headers=t["auth"]).json()["count"] == 1
    assert client.get("/v1/billing/usage?status=failed", headers=t["auth"]).json()["count"] == 0
    assert client.get("/v1/billing/usage?limit=1&offset=1", headers=t["auth"]).json()["count"] == 1

    # 默认对账期（近 30 天）包含两条
    st = client.get("/v1/billing/statement", headers=t["auth"]).json()
    assert st["usage"]["total_nano"] == total and st["usage"]["events"] == 2
    assert [m["model"] for m in st["usage"]["by_model"]] == ["gpt-4o", "gpt-4o-mini"]
    assert st["usage"]["by_model"][0]["amount_nano"] == now_cost
    assert st["ledger"]["topup_nano"] == 100_000_000_000
    assert st["ledger"]["usage_charge_nano"] == total
    assert st["ledger"]["net_change_nano"] == 100_000_000_000 - total
    assert st["wallet"]["balance_nano"] == 100_000_000_000 - total

    # 指定时间范围：只包含近 1 天的事件（+00:00 在查询串中需编码，这里改用 Z 形式）
    start = (now - timedelta(days=1)).isoformat().replace("+00:00", "Z")
    end = (now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    st = client.get(f"/v1/billing/statement?start={start}&end={end}", headers=t["auth"]).json()
    assert st["usage"]["total_nano"] == now_cost and st["usage"]["events"] == 1
    assert [m["model"] for m in st["usage"]["by_model"]] == ["gpt-4o"]
    # 账本资金流按入账时间统计，仍包含全部
    assert st["ledger"]["usage_charge_nano"] == total

    # 非法时间范围
    r = client.get(f"/v1/billing/statement?start={end}&end={start}", headers=t["auth"])
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_time_range"

    # Admin 也可以查看同样账单（未认证不可访问）
    r = client.get(f"/admin/v1/tenants/{t['id']}/statement", headers=ADMIN_HEADERS)
    assert r.status_code == 200 and r.json()["usage"]["total_nano"] == total
    assert client.get(f"/admin/v1/tenants/{t['id']}/statement").status_code == 401
