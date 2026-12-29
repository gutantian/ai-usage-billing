from __future__ import annotations

import time

from .conftest import ADMIN_HEADERS

MINI_IN = 150
MINI_OUT = 600


def _authorize(client, tenant, *, request_key=None, **body):
    headers = dict(tenant["auth"])
    if request_key:
        headers["Idempotency-Key"] = request_key
    body.setdefault("model", "gpt-4o-mini")
    return client.post("/v1/billing/authorize", json=body, headers=headers)


def test_authorize_capture_full_flow(client, make_tenant):
    t = make_tenant(recharge="10")
    r = _authorize(client, t, input_tokens=1000, max_output_tokens=100)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["idempotent_replay"] is False
    res = data["reservation"]
    res_id = res["id"]
    hold = 1000 * MINI_IN + 100 * MINI_OUT  # 210,000 nano
    assert res["amount_nano"] == hold and res["status"] == "held"
    assert res["expires_at"] and res["price_book_version"] == 1
    assert data["wallet"]["balance_nano"] == 10_000_000_000
    assert data["wallet"]["frozen_nano"] == hold
    assert data["wallet"]["available_nano"] == 10_000_000_000 - hold
    # 预授权不产生账本分录
    ledger = client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]
    assert len(ledger) == 1

    # 捕获：实际 input 1000 output 50 -> 150,000 + 30,000 = 180,000
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 1000, "output_tokens": 50, "event_id": "call-1", "metadata": {"trace": "abc"}},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    data = r.json()
    actual = 1000 * MINI_IN + 50 * MINI_OUT
    assert data["idempotent_replay"] is False
    assert data["reservation"]["status"] == "captured"
    assert data["reservation"]["actual_amount_nano"] == actual == 180_000
    usage = data["usage"]
    assert usage["event_id"] == "call-1" and usage["status"] == "billed"
    assert usage["source"] == "reservation" and usage["reservation_id"] == res_id
    assert usage["amount_nano"] == actual and usage["price_book_version"] == 1
    assert usage["metadata"] == {"trace": "abc"}
    wallet = data["wallet"]
    assert wallet["frozen_nano"] == 0
    assert wallet["balance_nano"] == 10_000_000_000 - actual
    assert wallet["available_nano"] == 10_000_000_000 - actual
    assert data["reservation"]["usage_event_id"] == usage["id"]

    # 账本：充值 + 捕获扣费
    ledger = client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]
    assert len(ledger) == 2
    charge = next(e for e in ledger if e["entry_type"] == "usage")
    assert charge["amount_nano"] == -actual
    assert charge["reference_type"] == "reservation" and charge["reference_id"] == res_id
    assert charge["balance_after_nano"] == 10_000_000_000 - actual

    # 重复捕获（不带 event_id）：幂等返回首次结果，不重复扣费
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 1, "output_tokens": 1},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    replay = r.json()
    assert replay["idempotent_replay"] is True
    assert replay["usage"]["id"] == usage["id"] and replay["usage"]["amount_nano"] == actual
    assert replay["wallet"]["balance_nano"] == 10_000_000_000 - actual
    # 重复捕获（携带首次 event_id）同样幂等
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 1000, "output_tokens": 50, "event_id": "call-1"},
        headers=t["auth"],
    )
    assert r.status_code == 200 and r.json()["idempotent_replay"] is True
    # 已捕获后携带不同 event_id：冲突
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 1000, "output_tokens": 50, "event_id": "call-2"},
        headers=t["auth"],
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "reservation_already_captured"
    # 已捕获后不可释放
    r = client.post(f"/v1/billing/reservations/{res_id}/release", headers=t["auth"])
    assert r.status_code == 409 and r.json()["error"]["code"] == "reservation_already_captured"
    # 账本仍只有 2 条
    assert len(client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]) == 2


def test_capture_actual_greater_than_hold(client, make_tenant):
    t = make_tenant(recharge="10")
    r = _authorize(client, t, input_tokens=100, max_output_tokens=10)
    res_id = r.json()["reservation"]["id"]
    hold = 100 * MINI_IN + 10 * MINI_OUT  # 21,000
    assert r.json()["reservation"]["amount_nano"] == hold
    # 实际用量远超预授权，但余额充足：按实际金额扣费，不额外拦截
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 1000, "output_tokens": 1000},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    actual = 1000 * MINI_IN + 1000 * MINI_OUT  # 750,000
    data = r.json()
    assert data["usage"]["event_id"] == f"capture:{res_id}"
    assert data["reservation"]["actual_amount_nano"] == actual
    assert data["wallet"]["frozen_nano"] == 0
    assert data["wallet"]["balance_nano"] == 10_000_000_000 - actual


def test_authorize_idempotency(client, make_tenant):
    t = make_tenant(recharge="10")
    r1 = _authorize(client, t, request_key="req-1", input_tokens=1000, max_output_tokens=100)
    assert r1.status_code == 200 and r1.json()["idempotent_replay"] is False
    res_id = r1.json()["reservation"]["id"]
    hold = r1.json()["reservation"]["amount_nano"]

    # 相同 key 重放：返回同一预授权，不重复冻结
    r2 = _authorize(client, t, request_key="req-1", input_tokens=1000, max_output_tokens=100)
    assert r2.status_code == 200
    assert r2.json()["idempotent_replay"] is True
    assert r2.json()["reservation"]["id"] == res_id
    assert r2.json()["wallet"]["frozen_nano"] == hold

    # 相同 key、相同 model（即使估算参数不同）仍返回原预授权
    r3 = _authorize(client, t, request_key="req-1", input_tokens=9999, max_output_tokens=9999)
    assert r3.status_code == 200 and r3.json()["reservation"]["id"] == res_id
    assert r3.json()["wallet"]["frozen_nano"] == hold

    # 相同 key 不同 model：冲突
    r4 = _authorize(client, t, request_key="req-1", model="gpt-4o", input_tokens=10)
    assert r4.status_code == 409 and r4.json()["error"]["code"] == "idempotency_key_conflict"

    # 不同 key / 无 key 各自生成新预授权
    r5 = _authorize(client, t, request_key="req-2", input_tokens=1000, max_output_tokens=100)
    assert r5.json()["idempotent_replay"] is False and r5.json()["reservation"]["id"] != res_id
    assert r5.json()["wallet"]["frozen_nano"] == 2 * hold

    # 超长幂等键
    r6 = _authorize(client, t, request_key="k" * 129, input_tokens=10)
    assert r6.status_code == 400 and r6.json()["error"]["code"] == "invalid_request_key"


def test_release_and_capture_after_release(client, make_tenant):
    t = make_tenant(recharge="10")
    r = _authorize(client, t, input_tokens=1000, max_output_tokens=100)
    res_id = r.json()["reservation"]["id"]
    hold = r.json()["reservation"]["amount_nano"]

    r = client.post(f"/v1/billing/reservations/{res_id}/release", headers=t["auth"])
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["idempotent_replay"] is False
    assert data["reservation"]["status"] == "released"
    assert data["wallet"]["frozen_nano"] == 0
    assert data["wallet"]["balance_nano"] == 10_000_000_000  # 未扣款
    assert data["wallet"]["available_nano"] == 10_000_000_000

    # 重复释放幂等
    r = client.post(f"/v1/billing/reservations/{res_id}/release", headers=t["auth"])
    assert r.status_code == 200 and r.json()["idempotent_replay"] is True
    assert r.json()["reservation"]["status"] == "released"

    # 释放后不可捕获
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 10, "output_tokens": 10},
        headers=t["auth"],
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "reservation_released"
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["frozen_nano"] == 0 and bal["balance_nano"] == 10_000_000_000
    assert len(client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]) == 1


def test_expired_reservation_released_lazily(client, make_tenant):
    t = make_tenant(recharge="10")
    r = _authorize(client, t, input_tokens=1000, max_output_tokens=100, ttl_seconds=1)
    res_id = r.json()["reservation"]["id"]
    assert r.json()["wallet"]["frozen_nano"] > 0
    time.sleep(1.1)
    # 任意余额读取即可触发过期释放
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["frozen_nano"] == 0 and bal["balance_nano"] == 10_000_000_000
    r = client.get(f"/v1/billing/reservations/{res_id}", headers=t["auth"])
    assert r.status_code == 200 and r.json()["status"] == "expired"
    # 过期释放视为幂等重放
    r = client.post(f"/v1/billing/reservations/{res_id}/release", headers=t["auth"])
    assert r.status_code == 200 and r.json()["idempotent_replay"] is True
    # 对账保持平衡
    rec = client.get("/admin/v1/reconciliation", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is True, rec


def test_capture_after_hold_expired_still_charges(client, make_tenant):
    # 恰好只够冻结 21,000 nano 的余额；捕获前预授权过期
    t = make_tenant(recharge="0.000021", threshold="0")
    r = _authorize(client, t, input_tokens=100, max_output_tokens=10, ttl_seconds=1)
    assert r.status_code == 200, r.text
    res_id = r.json()["reservation"]["id"]
    assert r.json()["reservation"]["amount_nano"] == 21_000
    time.sleep(1.1)

    # 预授权过期后仍按原价目表结算已交付的用量，允许透支
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 1000, "output_tokens": 1000, "event_id": "late-call"},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    data = r.json()
    actual = 1000 * MINI_IN + 1000 * MINI_OUT  # 750,000
    assert data["reservation"]["status"] == "captured"
    assert data["reservation"]["actual_amount_nano"] == actual
    assert data["usage"]["status"] == "billed" and data["usage"]["amount_nano"] == actual
    assert data["wallet"]["frozen_nano"] == 0
    assert data["wallet"]["balance_nano"] == 21_000 - actual == -729_000
    assert data["wallet"]["available_nano"] == -729_000

    # 产生透支告警；后续预授权被余额不足拦截
    open_alerts = client.get(f"/v1/billing/alerts?status=open", headers=t["auth"]).json()["items"]
    assert any(a["type"] == "overdraft" for a in open_alerts)
    r = _authorize(client, t, input_tokens=10, max_output_tokens=10)
    assert r.status_code == 402

    # 对账：无硬性不一致，但透支列为 warning
    rec = client.get(f"/admin/v1/reconciliation?tenant_id={t['id']}", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is True, rec
    assert [w["code"] for w in rec["warnings"]] == ["overdraft"]
    tx = {x["tenant_id"]: x for x in rec["tenants"]}[t["id"]]
    assert tx["balance_nano"] == -729_000 and tx["ok"] is True


def test_maintenance_expire_endpoint(client, make_tenant):
    a = make_tenant(name="Exp A", recharge="10")
    b = make_tenant(name="Exp B", recharge="10")
    for t in (a, b):
        r = _authorize(client, t, input_tokens=1000, max_output_tokens=100, ttl_seconds=1)
        assert r.status_code == 200
    assert client.post("/admin/v1/maintenance/expire-reservations", headers=ADMIN_HEADERS).json()["expired"] == 0
    time.sleep(1.1)
    r = client.post("/admin/v1/maintenance/expire-reservations", headers=ADMIN_HEADERS)
    assert r.status_code == 200 and r.json()["expired"] == 2
    for t in (a, b):
        bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
        assert bal["frozen_nano"] == 0 and bal["balance_nano"] == 10_000_000_000
        items = client.get("/v1/billing/reservations", headers=t["auth"]).json()["items"]
        assert items[0]["status"] == "expired"


def test_capture_unpriced_meter_rolls_back(client, make_tenant):
    t = make_tenant(recharge="10")
    # embedding 模型只定价 input_tokens；预授权 hold = 10000 * 20 = 200,000
    r = _authorize(client, t, model="text-embedding-3-small", input_tokens=10000)
    assert r.status_code == 200, r.text
    res_id = r.json()["reservation"]["id"]
    assert r.json()["reservation"]["amount_nano"] == 200_000

    # 捕获时出现未定价的 output_tokens -> 422，整个事务回滚，预授权保持 held
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"output_tokens": 10},
        headers=t["auth"],
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "meter_not_priced"
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["frozen_nano"] == 200_000 and bal["balance_nano"] == 10_000_000_000
    assert client.get(f"/v1/billing/reservations/{res_id}", headers=t["auth"]).json()["status"] == "held"
    # 不产生失败事件或账本分录
    assert client.get("/v1/billing/usage", headers=t["auth"]).json()["items"] == []
    assert len(client.get("/v1/billing/ledger", headers=t["auth"]).json()["items"]) == 1

    # 使用合法的 input_tokens 重新捕获成功
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 10000},
        headers=t["auth"],
    )
    assert r.status_code == 200, r.text
    assert r.json()["usage"]["amount_nano"] == 200_000
    assert r.json()["wallet"]["balance_nano"] == 10_000_000_000 - 200_000
    assert r.json()["wallet"]["frozen_nano"] == 0


def test_capture_validation_and_not_found(client, make_tenant):
    t = make_tenant(recharge="10")
    r = _authorize(client, t, input_tokens=100, max_output_tokens=10)
    res_id = r.json()["reservation"]["id"]
    # 零用量被拒绝
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": 0, "output_tokens": 0, "gpu_seconds": 0},
        headers=t["auth"],
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error"
    # 负用量被拒绝
    r = client.post(
        f"/v1/billing/reservations/{res_id}/capture",
        json={"input_tokens": -5},
        headers=t["auth"],
    )
    assert r.status_code == 422
    # 预授权未被破坏
    assert client.get(f"/v1/billing/reservations/{res_id}", headers=t["auth"]).json()["status"] == "held"
    # 不存在的预授权
    r = client.post(
        "/v1/billing/reservations/res_missing/capture",
        json={"input_tokens": 1},
        headers=t["auth"],
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "reservation_not_found"
    r = client.post("/v1/billing/reservations/res_missing/release", headers=t["auth"])
    assert r.status_code == 404
    r = client.get("/v1/billing/reservations/res_missing", headers=t["auth"])
    assert r.status_code == 404
