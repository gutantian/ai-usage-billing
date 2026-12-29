from __future__ import annotations

from .conftest import ADMIN_HEADERS


def test_health_ready_docs_and_dashboard(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert r.headers.get("X-Request-ID")
    r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["status"] == "ready"
    r = client.get("/docs")
    assert r.status_code == 200 and "Swagger UI" in r.text
    r = client.get("/")
    assert r.status_code == 200 and "计费控制台" in r.text
    # OpenAPI 暴露关键路径
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for expected in (
        "/admin/v1/tenants",
        "/admin/v1/price-books",
        "/admin/v1/reconciliation",
        "/v1/billing/authorize",
        "/v1/billing/reservations/{reservation_id}/capture",
        "/v1/usage/events",
    ):
        assert expected in paths


def test_admin_auth_required(client):
    assert client.get("/admin/v1/overview").status_code == 401
    r = client.get("/admin/v1/overview", headers={"X-Admin-Token": "wrong"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_admin_token"
    # Bearer 方式同样可用
    r = client.get("/admin/v1/overview", headers={"Authorization": "Bearer test-admin-token"})
    assert r.status_code == 200
    assert r.json()["totals"]["tenants"] == 0


def test_tenant_creation_slug_conflict_and_key_hiding(client, make_tenant):
    t1 = make_tenant(name="Alpha AI", slug="alpha-ai")
    assert t1["key"].startswith("sk_bill_")
    # 重复 slug
    r = client.post(
        "/admin/v1/tenants",
        json={"name": "Another", "slug": "alpha-ai"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "slug_taken"
    # Key 列表不回显明文或 hash
    r = client.get(f"/admin/v1/tenants/{t1['id']}/keys", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    assert t1["key"] not in r.text
    assert "key_hash" not in items[0]
    assert items[0]["key_prefix"] == t1["key"][:16]
    assert items[0]["key_prefix"] != t1["key"]


def test_tenant_auth_and_key_lifecycle(client, make_tenant):
    t = make_tenant(name="Beta AI", recharge="20")
    # 无 Key / 错误 Key
    assert client.get("/v1/billing/balance").status_code == 401
    r = client.get("/v1/billing/balance", headers={"Authorization": "Bearer sk_bill_not-a-key"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"
    # 正确 Key
    r = client.get("/v1/billing/balance", headers=t["auth"])
    assert r.status_code == 200
    assert r.json()["balance_usd"] == "20.00"
    # 新签 Key 可并行使用，吊销后失效
    r = client.post(
        f"/admin/v1/tenants/{t['id']}/keys",
        json={"name": "second"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 201
    second_key = r.json()["raw_api_key"]
    assert client.get("/v1/billing/balance", headers={"Authorization": f"Bearer {second_key}"}).status_code == 200
    key_id = r.json()["api_key"]["id"]
    r = client.delete(f"/admin/v1/tenants/{t['id']}/keys/{key_id}", headers=ADMIN_HEADERS)
    assert r.status_code == 200 and r.json()["active"] is False
    r = client.get("/v1/billing/balance", headers={"Authorization": f"Bearer {second_key}"})
    assert r.status_code == 401
    # 第一个 Key 仍有效
    assert client.get("/v1/billing/balance", headers=t["auth"]).status_code == 200

    # 暂停租户后 Key 被拒绝
    r = client.patch(f"/admin/v1/tenants/{t['id']}", json={"status": "suspended"}, headers=ADMIN_HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "suspended"
    r = client.get("/v1/billing/balance", headers=t["auth"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "tenant_suspended"
    # 恢复
    client.patch(f"/admin/v1/tenants/{t['id']}", json={"status": "active"}, headers=ADMIN_HEADERS)
    assert client.get("/v1/billing/balance", headers=t["auth"]).status_code == 200


def test_tenant_isolation(client, make_tenant):
    a = make_tenant(name="Tenant A", recharge="50")
    b = make_tenant(name="Tenant B", recharge="10")

    # A 预授权
    r = client.post(
        "/v1/billing/authorize",
        json={"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 100},
        headers=a["auth"],
    )
    assert r.status_code == 200, r.text
    res_id = r.json()["reservation"]["id"]
    amount = r.json()["reservation"]["amount_nano"]
    assert amount > 0

    # B 不能读取 / 捕获 / 释放 A 的预授权
    for method, path, kwargs in (
        ("get", f"/v1/billing/reservations/{res_id}", {}),
        ("post", f"/v1/billing/reservations/{res_id}/capture", {"json": {"input_tokens": 1, "output_tokens": 1}}),
        ("post", f"/v1/billing/reservations/{res_id}/release", {}),
    ):
        resp = getattr(client, method)(path, headers=b["auth"], **kwargs)
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "reservation_not_found"

    # B 通过 usage event 引用 A 的预授权也只会记录失败事件，不影响 A
    r = client.post(
        "/v1/usage/events",
        json={
            "events": [
                {
                    "event_id": "cross-tenant-attempt",
                    "model": "gpt-4o-mini",
                    "input_tokens": 10,
                    "reservation_id": res_id,
                }
            ]
        },
        headers=b["auth"],
    )
    assert r.status_code == 200
    ev = r.json()["results"][0]["event"]
    assert ev["status"] == "failed" and ev["error"] == "reservation_not_found"

    # A 的预授权仍然 held，B 的钱包未变
    r = client.get(f"/v1/billing/reservations/{res_id}", headers=a["auth"])
    assert r.json()["status"] == "held"
    r = client.get("/v1/billing/balance", headers=b["auth"])
    assert r.json()["balance_usd"] == "10.00" and r.json()["frozen_nano"] == 0
    r = client.get("/v1/billing/ledger", headers=b["auth"])
    assert len(r.json()["items"]) == 1  # 仅充值
    # A 的冻结仍在
    r = client.get("/v1/billing/balance", headers=a["auth"])
    assert r.json()["frozen_nano"] == amount


def test_validation_error_shape(client, make_tenant):
    t = make_tenant(recharge="10")
    r = client.post(
        f"/admin/v1/tenants/{t['id']}/wallet/recharge",
        json={"amount_usd": "-5"},
        headers=ADMIN_HEADERS,
    )
    assert r.status_code == 422
    body = r.json()
    assert body["error"]["code"] == "validation_error"
    assert isinstance(body["error"]["details"], list)
