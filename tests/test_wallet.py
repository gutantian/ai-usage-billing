from __future__ import annotations

from .conftest import ADMIN_HEADERS


def _recharge(client, tenant_id, amount, *, key=None, description="topup"):
    headers = dict(ADMIN_HEADERS)
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post(
        f"/admin/v1/tenants/{tenant_id}/wallet/recharge",
        json={"amount_usd": amount, "description": description},
        headers=headers,
    )


def _adjust(client, tenant_id, amount, *, key=None, description="adjustment"):
    headers = dict(ADMIN_HEADERS)
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post(
        f"/admin/v1/tenants/{tenant_id}/wallet/adjust",
        json={"amount_usd": amount, "description": description},
        headers=headers,
    )


def test_recharge_and_idempotency(client, make_tenant):
    t = make_tenant(name="Wallet AI")
    tid = t["id"]
    r = _recharge(client, tid, "10.50", key="topup-1", description="first")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["idempotent_replay"] is False
    assert data["wallet"]["balance_nano"] == 10_500_000_000
    assert data["wallet"]["balance_usd"] == "10.50"
    assert data["ledger_entry"]["entry_type"] == "topup"
    assert data["ledger_entry"]["amount_nano"] == 10_500_000_000
    assert data["ledger_entry"]["balance_after_nano"] == 10_500_000_000
    entry_id = data["ledger_entry"]["id"]

    # 相同幂等键 + 相同金额：重放，不重复入账
    r = _recharge(client, tid, "10.50", key="topup-1", description="first")
    assert r.status_code == 200
    replay = r.json()
    assert replay["idempotent_replay"] is True
    assert replay["ledger_entry"]["id"] == entry_id
    assert replay["wallet"]["balance_nano"] == 10_500_000_000

    # 相同幂等键 + 不同金额：冲突
    r = _recharge(client, tid, "20", key="topup-1")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "idempotency_key_conflict"

    # 新幂等键正常累加
    r = _recharge(client, tid, "0.000000001", key="topup-2")
    assert r.json()["idempotent_replay"] is False
    assert r.json()["wallet"]["balance_nano"] == 10_500_000_001
    assert r.json()["wallet"]["balance_usd"] == "10.500000001"

    # 无幂等键的两次请求是两笔独立入账
    assert _recharge(client, tid, "1").json()["wallet"]["balance_nano"] == 11_500_000_001
    assert _recharge(client, tid, "1").json()["wallet"]["balance_nano"] == 12_500_000_001

    ledger = client.get(f"/admin/v1/tenants/{tid}/ledger", headers=ADMIN_HEADERS).json()["items"]
    assert len(ledger) == 4
    # 倒序：最新在前
    assert ledger[0]["amount_nano"] == 1_000_000_000
    assert ledger[-1]["id"] == entry_id
    # balance_after 链与当前余额一致
    assert ledger[0]["balance_after_nano"] == 12_500_000_001
    for newer, older in zip(ledger, ledger[1:]):
        assert newer["balance_after_nano"] == older["balance_after_nano"] + newer["amount_nano"]


def test_money_validation(client, make_tenant):
    t = make_tenant()
    for bad in ("0", "-1", "1.0000000001", "abc", "NaN"):
        r = _recharge(client, t["id"], bad)
        assert r.status_code == 422, (bad, r.text)
        assert r.json()["error"]["code"] == "validation_error"
    # 调整金额不能为 0
    r = _adjust(client, t["id"], "0", description="zero")
    assert r.status_code == 422
    # 超长幂等键
    r = _recharge(client, t["id"], "1", key="k" * 101)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_idempotency_key"


def test_adjustments_and_credit_limit(client, make_tenant):
    t = make_tenant(recharge="10", credit_limit="5")
    tid = t["id"]
    r = _adjust(client, tid, "-3", key="adj-1", description="service credit correction")
    assert r.status_code == 200, r.text
    assert r.json()["wallet"]["balance_nano"] == 7_000_000_000
    assert r.json()["ledger_entry"]["entry_type"] == "adjustment"
    assert r.json()["ledger_entry"]["amount_nano"] == -3_000_000_000
    # 幂等重放
    r = _adjust(client, tid, "-3", key="adj-1")
    assert r.json()["idempotent_replay"] is True
    assert r.json()["wallet"]["balance_nano"] == 7_000_000_000
    # 同 key 不同金额冲突
    r = _adjust(client, tid, "-4", key="adj-1")
    assert r.status_code == 409 and r.json()["error"]["code"] == "idempotency_key_conflict"
    # 正向调整
    assert _adjust(client, tid, "2.5", key="adj-2").json()["wallet"]["balance_usd"] == "9.50"
    # 允许扣到信用额度边界：balance 9.5, credit 5 -> 最多扣 14.5 -> balance -5
    r = _adjust(client, tid, "-14.5", key="adj-3")
    assert r.status_code == 200
    assert r.json()["wallet"]["balance_usd"] == "-5.00"
    assert r.json()["wallet"]["available_usd"] == "0.00"
    # 超出信用额度被拒绝，余额不变
    r = _adjust(client, tid, "-0.01")
    assert r.status_code == 409 and r.json()["error"]["code"] == "adjustment_exceeds_credit_limit"
    assert client.get(f"/admin/v1/tenants/{tid}/wallet", headers=ADMIN_HEADERS).json()["balance_usd"] == "-5.00"
    # 不存在的租户
    r = _recharge(client, "ten_missing", "1")
    assert r.status_code == 404 and r.json()["error"]["code"] == "tenant_not_found"


def test_low_balance_alert_lifecycle(client, make_tenant):
    t = make_tenant(recharge="4", threshold="5")
    tid = t["id"]
    alerts = client.get(f"/admin/v1/tenants/{tid}/alerts?status=open", headers=ADMIN_HEADERS).json()["items"]
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert["type"] == "low_balance" and alert["status"] == "open"
    assert alert["available_nano"] == 4_000_000_000 and alert["threshold_nano"] == 5_000_000_000

    # 充值后高于阈值 -> 自动恢复
    _recharge(client, tid, "10")
    alerts = client.get(f"/admin/v1/tenants/{tid}/alerts?status=open", headers=ADMIN_HEADERS).json()["items"]
    assert alerts == []
    resolved = client.get(f"/admin/v1/tenants/{tid}/alerts?status=resolved", headers=ADMIN_HEADERS).json()["items"]
    assert len(resolved) == 1 and resolved[0]["resolved_at"] is not None

    # 再次跌破阈值 -> 生成新的 open 告警（不复用历史 resolved）
    _adjust(client, tid, "-10", description="debit")
    alerts = client.get(f"/v1/billing/alerts?status=open", headers=t["auth"]).json()["items"]
    assert len(alerts) == 1 and alerts[0]["type"] == "low_balance"
    historical = client.get(f"/v1/billing/alerts", headers=t["auth"]).json()["items"]
    assert len(historical) == 2

    # 关闭阈值（PATCH null）后告警解除且不再触发
    r = client.patch(
        f"/admin/v1/tenants/{tid}",
        json={"low_balance_threshold_usd": None},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200
    assert r.json()["wallet"]["low_balance_threshold_nano"] is None
    alerts = client.get(f"/admin/v1/tenants/{tid}/alerts?status=open", headers=ADMIN_HEADERS).json()["items"]
    assert alerts == []
    _adjust(client, tid, "-0.5")
    alerts = client.get(f"/admin/v1/tenants/{tid}/alerts?status=open", headers=ADMIN_HEADERS).json()["items"]
    assert alerts == []

    # 手动 resolve 端点
    r = client.patch(
        f"/admin/v1/tenants/{tid}",
        json={"low_balance_threshold_usd": "100"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 200
    open_alert = client.get(f"/v1/billing/alerts?status=open", headers=t["auth"]).json()["items"][0]
    r = client.post(f"/admin/v1/alerts/{open_alert['id']}/resolve", headers=ADMIN_HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "resolved" and r.json()["resolved_at"]


def test_insufficient_funds_gate_and_credit_limit(client, make_tenant):
    t = make_tenant(recharge="1", credit_limit="2", threshold="0")
    # gpt-4o: 1M input ($2.50) + 100k output ($1.00) = 3.5 USD，超过可用 3 USD
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o", "input_tokens": 1_000_000, "max_output_tokens": 100_000},
        headers=t["auth"],
    )
    assert r.status_code == 402, r.text
    err = r.json()["error"]
    assert err["code"] == "insufficient_funds"
    assert err["details"]["available_nano"] == 3_000_000_000
    assert err["details"]["required_nano"] == 3_500_000_000
    assert err["details"]["available_usd"] == "3.00"
    assert err["details"]["required_usd"] == "3.50"

    # 拦截后钱包不变，但预警已持久化
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 1_000_000_000 and bal["frozen_nano"] == 0
    open_alerts = client.get(f"/admin/v1/tenants/{t['id']}/alerts?status=open", headers=ADMIN_HEADERS).json()["items"]
    assert len(open_alerts) == 1
    assert open_alerts[0]["type"] == "insufficient_funds"
    assert open_alerts[0]["metadata"]["required_nano"] == 3_500_000_000

    # 重复拦截不会产生重复告警，且保留最大 required
    # gpt-4o 1.5M input = 3.75 USD > 可用 3 USD，也大于首次的 3.5 USD
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o", "input_tokens": 1_500_000, "max_output_tokens": 0},
        headers=t["auth"],
    )
    assert r.status_code == 402
    open_alerts = client.get(f"/admin/v1/tenants/{t['id']}/alerts?status=open", headers=ADMIN_HEADERS).json()["items"]
    assert len(open_alerts) == 1
    assert open_alerts[0]["metadata"]["required_nano"] == 3_750_000_000

    # 充值 1 USD 后可用 4 USD >= 3.75 -> 告警自动恢复，并可以成功预授权
    _recharge(client, t["id"], "1")
    assert client.get(f"/admin/v1/tenants/{t['id']}/alerts?status=open", headers=ADMIN_HEADERS).json()["items"] == []
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o", "input_tokens": 1_000_000, "max_output_tokens": 100_000},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["reservation"]["amount_nano"] == 3_500_000_000
    assert data["wallet"]["frozen_nano"] == 3_500_000_000
    assert data["wallet"]["balance_nano"] == 2_000_000_000
    assert data["wallet"]["available_nano"] == 500_000_000
    assert data["wallet"]["available_usd"] == "0.50"
    assert data["wallet"]["credit_limit_usd"] == "2.00"

    # 释放冻结后恢复可用额度
    res_id = data["reservation"]["id"]
    r = client.post(f"/v1/billing/reservations/{res_id}/release", headers=t["auth"])
    assert r.status_code == 200
    assert r.json()["wallet"]["frozen_nano"] == 0
    assert r.json()["wallet"]["available_nano"] == 4_000_000_000


def test_tenant_list_and_patch(client, make_tenant):
    a = make_tenant(name="List A", recharge="5", slug="list-a")
    b = make_tenant(name="List B")
    items = client.get("/admin/v1/tenants", headers=ADMIN_HEADERS).json()["items"]
    assert {i["slug"] for i in items} == {"list-a", "list-b"}
    r = client.patch(f"/admin/v1/tenants/{a['id']}", json={"name": "List A2", "credit_limit_usd": "12.5"}, headers=ADMIN_HEADERS)
    assert r.status_code == 200
    data = r.json()
    assert data["name"] == "List A2" and data["wallet"]["credit_limit_usd"] == "12.50"
    # 未提供的字段保持不变
    assert data["wallet"]["balance_usd"] == "5.00" and data["status"] == "active"
    r = client.patch("/admin/v1/tenants/ten_none", json={"name": "x"}, headers=ADMIN_HEADERS)
    assert r.status_code == 404
