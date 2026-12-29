from __future__ import annotations

import time

from sqlalchemy import func, select

from app.cli import seed_demo
from app.database import SessionLocal
from app.models import LedgerEntry, UsageEvent, Wallet

from .conftest import ADMIN_HEADERS


def _run_complex_flow(client, t):
    auth = t["auth"]
    tid = t["id"]
    # 充值 + 调账
    client.post(
        f"/admin/v1/tenants/{tid}/wallet/recharge",
        json={"amount_usd": "20"},
        headers={**ADMIN_HEADERS, "Idempotency-Key": "flow-topup"},
    )
    client.post(
        f"/admin/v1/tenants/{tid}/wallet/adjust",
        json={"amount_usd": "-1.25", "description": "credit correction"},
        headers=ADMIN_HEADERS,
    )
    # 预留 -> 捕获
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 100},
        headers=auth,
    )
    res1 = r.json()["reservation"]["id"]
    client.post(
        f"/v1/billing/reservations/{res1}/capture",
        json={"input_tokens": 1000, "output_tokens": 50},
        headers=auth,
    )
    # 预留 -> 释放
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o", "input_tokens": 100, "max_output_tokens": 10},
        headers=auth,
    )
    client.post(f"/v1/billing/reservations/{r.json()['reservation']['id']}/release", headers=auth)
    # 预留 -> 保持冻结（尚未捕获）
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "llama-3.1-70b-gpu", "input_tokens": 100, "max_output_tokens": 10, "gpu_seconds": 30},
        headers=auth,
    )
    assert r.status_code == 200, r.text
    # 批量直接入账：成功 + 未知模型失败
    client.post(
        "/v1/usage/events",
        json={
            "events": [
                {"event_id": "flow-1", "model": "gpt-4o", "input_tokens": 1000, "output_tokens": 100},
                {"event_id": "flow-2", "model": "ghost", "input_tokens": 10},
                {"event_id": "flow-3", "model": "gpu-a100-80g", "gpu_seconds": 30},
            ]
        },
        headers=auth,
    )
    return r.json()["reservation"]


def test_reconciliation_ok_on_complex_flow(client, make_tenant):
    t = make_tenant(name="Recon AI")
    held = _run_complex_flow(client, t)
    rec = client.get("/admin/v1/reconciliation", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is True, rec
    assert rec["issues"] == []
    assert rec["tenants_checked"] == 1
    tx = rec["tenants"][0]
    assert tx["tenant_id"] == t["id"] and tx["ok"] is True
    assert tx["balance_nano"] == tx["ledger_sum_nano"]
    assert tx["frozen_nano"] == tx["held_reservations_amount_nano"] == held["amount_nano"]
    assert tx["held_reservations"] == 1
    usage_ledger = client.get(
        f"/admin/v1/tenants/{t['id']}/ledger?entry_type=usage", headers=ADMIN_HEADERS
    ).json()["items"]
    assert tx["billed_usage_nano"] == -sum(e["amount_nano"] for e in usage_ledger) > 0
    assert rec["warnings"] == []
    # 不存在的租户
    assert client.get("/admin/v1/reconciliation?tenant_id=ten_missing", headers=ADMIN_HEADERS).status_code == 404


def test_reconciliation_detects_balance_tamper(client, make_tenant):
    t = make_tenant(name="Tamper AI", recharge="10")
    session = SessionLocal()
    try:
        wallet = session.scalar(select(Wallet).where(Wallet.tenant_id == t["id"]))
        wallet.balance_nano += 123
        session.commit()
    finally:
        session.close()
    rec = client.get(f"/admin/v1/reconciliation?tenant_id={t['id']}", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is False
    issue = next(i for i in rec["issues"] if i["code"] == "balance_mismatch")
    assert issue["diff_nano"] == 123
    assert issue["actual_nano"] - issue["expected_nano"] == 123
    assert rec["tenants"][0]["ok"] is False


def test_reconciliation_detects_usage_and_frozen_mismatch(client, make_tenant):
    t = make_tenant(name="Tamper AI 2", recharge="10")
    r = client.post(
        "/v1/usage/events",
        json={"events": [{"event_id": "e1", "model": "gpt-4o-mini", "input_tokens": 1000}]},
        headers=t["auth"],
    )
    assert r.json()["results"][0]["event"]["status"] == "billed"
    # 篡改已计费用量事件的金额
    session = SessionLocal()
    try:
        ev = session.scalar(select(UsageEvent).where(UsageEvent.tenant_id == t["id"]))
        ev.amount_nano += 100
        session.commit()
    finally:
        session.close()
    rec = client.get("/admin/v1/reconciliation", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is False
    issue = next(i for i in rec["issues"] if i["code"] == "usage_amount_mismatch")
    assert issue["diff_nano"] == 100

    # 另建租户测试冻结金额不一致
    t2 = make_tenant(name="Tamper AI 3", recharge="10")
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o-mini", "input_tokens": 100, "max_output_tokens": 10},
        headers=t2["auth"],
    )
    hold = r.json()["reservation"]["amount_nano"]
    session = SessionLocal()
    try:
        wallet = session.scalar(select(Wallet).where(Wallet.tenant_id == t2["id"]))
        wallet.frozen_nano = 0
        session.commit()
    finally:
        session.close()
    rec = client.get(f"/admin/v1/reconciliation?tenant_id={t2['id']}", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is False
    issue = next(i for i in rec["issues"] if i["code"] == "frozen_mismatch")
    assert issue["expected_nano"] == hold and issue["actual_nano"] == 0


def test_overview_aggregates_and_expires_holds(client, make_tenant):
    a = make_tenant(name="Overview A", recharge="10")
    b = make_tenant(name="Overview B", recharge="5", threshold="100")
    r = client.post(
        "/v1/usage/events",
        json={"events": [{"event_id": "ov-1", "model": "gpt-4o-mini", "input_tokens": 1000}]},
        headers=a["auth"],
    )
    assert r.json()["results"][0]["event"]["status"] == "billed"
    # A 预留并等待过期
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 100, "ttl_seconds": 1},
        headers=a["auth"],
    )
    res_id = r.json()["reservation"]["id"]
    time.sleep(1.1)

    ov = client.get("/admin/v1/overview", headers=ADMIN_HEADERS).json()
    totals = ov["totals"]
    assert totals["tenants"] == 2 and totals["active_tenants"] == 2
    assert totals["balance_nano"] == 15_000_000_000 - 150_000
    assert totals["frozen_nano"] == 0  # overview 触发过期释放
    assert totals["available_nano"] == totals["balance_nano"] + totals["credit_limit_nano"]
    assert totals["open_alerts"] == 1  # B 的充值 5 <= 阈值 100
    assert ov["usage_24h"]["events"] == 1 and ov["usage_24h"]["amount_nano"] == 150_000
    assert ov["active_price_book"]["version"] == 1
    assert len(ov["active_price_book"]["items"]) >= 5
    assert len(ov["recent_usage"]) == 1 and ov["recent_usage"][0]["event_id"] == "ov-1"
    assert len(ov["recent_alerts"]) == 1 and ov["recent_alerts"][0]["type"] == "low_balance"
    assert {t["slug"] for t in ov["tenants"]} == {a["slug"], b["slug"]}
    # 预授权状态已过期，未捕获不扣款
    assert client.get(f"/v1/billing/reservations/{res_id}", headers=a["auth"]).json()["status"] == "expired"
    # 对账保持 ok
    rec = client.get("/admin/v1/reconciliation", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is True, rec


def test_seed_demo_is_idempotent(client):
    first = seed_demo()
    assert first["created"] is True
    assert first["tenant_slug"] == "demo"
    assert first["raw_api_key"].startswith("sk_bill_")
    assert first["balance_usd"] == "99.986067266"
    assert first["active_price_book"]["version"] == 1

    second = seed_demo()
    assert second["created"] is False and second["raw_api_key"] is None
    assert second["balance_usd"] == "99.986067266"
    assert second["tenant_id"] == first["tenant_id"]

    # 用 seed 返回的 Key 可以访问租户 API，且数据未重复
    auth = {"Authorization": f"Bearer {first['raw_api_key']}"}
    bal = client.get("/v1/billing/balance", headers=auth).json()
    assert bal["balance_usd"] == "99.986067266" and bal["frozen_nano"] == 0
    usage = client.get("/v1/billing/usage", headers=auth).json()
    assert usage["count"] == 3
    assert {e["event_id"] for e in usage["items"]} == {"seed-call-1", "seed-gpt4o-1", "seed-gpu-1"}
    assert sum(e["amount_nano"] for e in usage["items"]) == 13_932_734
    ledger = client.get("/v1/billing/ledger", headers=auth).json()["items"]
    assert sorted(e["entry_type"] for e in ledger) == ["topup", "usage", "usage", "usage"]
    rec = client.get("/admin/v1/reconciliation", headers=ADMIN_HEADERS).json()
    assert rec["ok"] is True and rec["issues"] == []

    # 数据库层面的确认
    session = SessionLocal()
    try:
        assert session.scalar(select(func.count()).select_from(UsageEvent)) == 3
        assert session.scalar(select(func.count()).select_from(LedgerEntry)) == 4
    finally:
        session.close()
