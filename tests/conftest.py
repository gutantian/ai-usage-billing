from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入 app 之前设置环境变量（数据库 / 管理员 Token）
_TEST_DIR = Path(tempfile.mkdtemp(prefix="billing-test-"))
os.environ["BILLING_DATABASE_URL"] = f"sqlite:///{(_TEST_DIR / 'test.db').as_posix()}"
os.environ["BILLING_ADMIN_TOKEN"] = "test-admin-token"
os.environ["BILLING_LOW_BALANCE_DEFAULT_USD"] = "5.00"
os.environ["BILLING_DEFAULT_MAX_OUTPUT_TOKENS"] = "1024"
os.environ["BILLING_DEFAULT_GPU_ESTIMATE_SECONDS"] = "60"
os.environ["BILLING_RESERVATION_TTL_SECONDS"] = "600"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.seed_data import DEFAULT_PRICE_ITEMS  # noqa: E402
from app.services import pricing  # noqa: E402

ADMIN_HEADERS = {"X-Admin-Token": "test-admin-token"}


@pytest.fixture(autouse=True)
def _clean_database():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def pricebook():
    session = SessionLocal()
    try:
        book = pricing.create_price_book(
            session, "Test AI price book", "test pricing", DEFAULT_PRICE_ITEMS
        )
        active = pricing.activate_price_book(session, book.id)
        session.commit()
        return {"id": active.id, "version": active.version}
    finally:
        session.close()


@pytest.fixture
def make_tenant(client, pricebook):
    """Create a tenant with an API key. Price book is active by default."""
    counter = {"n": 0}

    def _make(
        *,
        name: str = "Acme AI",
        slug: str | None = None,
        recharge: str | None = None,
        credit_limit: str = "0",
        threshold: str | None = None,
        key_name: str = "default",
        recharge_key: str | None = None,
    ) -> dict:
        counter["n"] += 1
        payload = {"name": name, "key_name": key_name, "credit_limit_usd": credit_limit}
        if slug is not None:
            payload["slug"] = slug
        if threshold is not None:
            payload["low_balance_threshold_usd"] = threshold
        resp = client.post("/admin/v1/tenants", json=payload, headers=ADMIN_HEADERS)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        tenant_id = data["tenant"]["id"]
        if recharge is not None:
            headers = dict(ADMIN_HEADERS)
            if recharge_key:
                headers["Idempotency-Key"] = recharge_key
            r = client.post(
                f"/admin/v1/tenants/{tenant_id}/wallet/recharge",
                json={"amount_usd": recharge, "description": "test topup"},
                headers=headers,
            )
            assert r.status_code == 200, r.text
        return {
            "id": tenant_id,
            "slug": data["tenant"]["slug"],
            "name": data["tenant"]["name"],
            "key": data["raw_api_key"],
            "auth": {"Authorization": f"Bearer {data['raw_api_key']}"},
            "key_id": data["api_key"]["id"],
        }

    return _make
