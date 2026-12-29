from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import require_admin
from ..errors import BillingError
from ..models import Alert, PriceBook, Tenant
from ..money import usd_to_nano
from ..schemas import (
    AdjustmentRequest,
    ApiKeyCreate,
    PriceBookCreate,
    RechargeRequest,
    TenantCreate,
    TenantUpdate,
)
from ..serializers import (
    serialize_alert,
    serialize_api_key,
    serialize_ledger_entry,
    serialize_price_book,
    serialize_reservation,
    serialize_tenant,
    serialize_usage_event,
    serialize_wallet,
)
from ..services import accounts, billing, pricing
from ..services.reconciliation import reconcile
from ..services.wallet import resolve_alert

router = APIRouter(prefix="/admin/v1", tags=["admin"], dependencies=[Depends(require_admin)])


# ---------------------------------------------------------------------------
# Tenants & API keys
# ---------------------------------------------------------------------------


@router.post("/tenants", status_code=201)
def create_tenant(payload: TenantCreate, db: Session = Depends(get_db)) -> dict:
    tenant, api_key, raw_key = accounts.create_tenant(db, payload)
    db.commit()
    return {
        "tenant": serialize_tenant(tenant),
        "api_key": serialize_api_key(api_key) if api_key else None,
        "raw_api_key": raw_key,
    }


@router.get("/tenants")
def list_tenants(db: Session = Depends(get_db)) -> dict:
    tenants = list(session_tenants(db))
    for tenant in tenants:
        billing.expire_stale_reservations(db, tenant.id)
    db.commit()
    return {"items": [serialize_tenant(t) for t in tenants], "count": len(tenants)}


def session_tenants(db: Session) -> list[Tenant]:
    return list(db.scalars(select(Tenant).order_by(Tenant.created_at.desc())).all())


@router.get("/tenants/{tenant_id}")
def get_tenant(tenant_id: str, db: Session = Depends(get_db)) -> dict:
    tenant = accounts.get_tenant_or_404(db, tenant_id)
    billing.expire_stale_reservations(db, tenant.id)
    db.commit()
    return serialize_tenant(tenant)


@router.patch("/tenants/{tenant_id}")
def update_tenant(tenant_id: str, payload: TenantUpdate, db: Session = Depends(get_db)) -> dict:
    tenant = accounts.update_tenant(db, tenant_id, payload)
    db.commit()
    return serialize_tenant(tenant)


@router.post("/tenants/{tenant_id}/keys", status_code=201)
def create_api_key(tenant_id: str, payload: ApiKeyCreate, db: Session = Depends(get_db)) -> dict:
    tenant = accounts.get_tenant_or_404(db, tenant_id)
    key, raw_key = accounts.create_api_key(db, tenant, payload.name)
    db.commit()
    return {"api_key": serialize_api_key(key), "raw_api_key": raw_key}


@router.get("/tenants/{tenant_id}/keys")
def list_api_keys(tenant_id: str, db: Session = Depends(get_db)) -> dict:
    keys = accounts.list_api_keys(db, tenant_id)
    return {"items": [serialize_api_key(k) for k in keys], "count": len(keys)}


@router.delete("/tenants/{tenant_id}/keys/{key_id}")
def revoke_api_key(tenant_id: str, key_id: str, db: Session = Depends(get_db)) -> dict:
    key = accounts.revoke_api_key(db, tenant_id, key_id)
    db.commit()
    return serialize_api_key(key)


# ---------------------------------------------------------------------------
# Wallet: recharge / adjust / read
# ---------------------------------------------------------------------------


@router.post("/tenants/{tenant_id}/wallet/recharge")
def recharge(
    tenant_id: str,
    payload: RechargeRequest,
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    entry, wallet, created = accounts.recharge(
        db,
        tenant_id,
        usd_to_nano(payload.amount_usd),
        payload.description,
        idempotency_key=idempotency_key,
    )
    db.commit()
    return {
        "wallet": serialize_wallet(wallet),
        "ledger_entry": serialize_ledger_entry(entry),
        "idempotent_replay": not created,
    }


@router.post("/tenants/{tenant_id}/wallet/adjust")
def adjust(
    tenant_id: str,
    payload: AdjustmentRequest,
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict:
    entry, wallet, created = accounts.adjust(
        db,
        tenant_id,
        usd_to_nano(payload.amount_usd),
        payload.description,
        idempotency_key=idempotency_key,
    )
    db.commit()
    return {
        "wallet": serialize_wallet(wallet),
        "ledger_entry": serialize_ledger_entry(entry),
        "idempotent_replay": not created,
    }


@router.get("/tenants/{tenant_id}/wallet")
def get_wallet(tenant_id: str, db: Session = Depends(get_db)) -> dict:
    tenant = accounts.get_tenant_or_404(db, tenant_id)
    wallet = billing.get_wallet_summary(db, tenant)
    db.commit()
    return serialize_wallet(wallet)


@router.get("/tenants/{tenant_id}/ledger")
def get_ledger(
    tenant_id: str,
    entry_type: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    accounts.get_tenant_or_404(db, tenant_id)
    entries = billing.list_ledger_entries(
        db, tenant_id, entry_type=entry_type, limit=limit, offset=offset
    )
    return {"items": [serialize_ledger_entry(e) for e in entries], "count": len(entries)}


@router.get("/tenants/{tenant_id}/usage")
def get_usage(
    tenant_id: str,
    status: str | None = None,
    model: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    accounts.get_tenant_or_404(db, tenant_id)
    events = billing.list_usage_events(
        db, tenant_id, status=status, model=model, limit=limit, offset=offset
    )
    return {"items": [serialize_usage_event(e) for e in events], "count": len(events)}


@router.get("/tenants/{tenant_id}/reservations")
def get_reservations(
    tenant_id: str,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    accounts.get_tenant_or_404(db, tenant_id)
    billing.expire_stale_reservations(db, tenant_id)
    db.commit()
    reservations = billing.list_reservations(
        db, tenant_id, status=status, limit=limit, offset=offset
    )
    return {"items": [serialize_reservation(r) for r in reservations], "count": len(reservations)}


@router.get("/tenants/{tenant_id}/alerts")
def get_tenant_alerts(
    tenant_id: str,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    accounts.get_tenant_or_404(db, tenant_id)
    alerts = billing.list_alerts(db, tenant_id, status=status, limit=limit, offset=offset)
    return {"items": [serialize_alert(a) for a in alerts], "count": len(alerts)}


@router.get("/tenants/{tenant_id}/statement")
def get_statement(
    tenant_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
    db: Session = Depends(get_db),
) -> dict:
    tenant = accounts.get_tenant_or_404(db, tenant_id)
    billing.expire_stale_reservations(db, tenant.id)
    statement = billing.build_statement(db, tenant, start, end)
    db.commit()
    return statement


# ---------------------------------------------------------------------------
# Price books
# ---------------------------------------------------------------------------


@router.post("/price-books", status_code=201)
def create_price_book(payload: PriceBookCreate, db: Session = Depends(get_db)) -> dict:
    book = pricing.create_price_book(db, payload.name, payload.note, payload.items)
    db.commit()
    return serialize_price_book(book)


@router.get("/price-books")
def list_price_books(
    status: str | None = None,
    db: Session = Depends(get_db),
) -> dict:
    stmt = select(PriceBook).order_by(PriceBook.version.desc())
    if status:
        stmt = stmt.where(PriceBook.status == status)
    books = list(db.scalars(stmt).all())
    return {"items": [serialize_price_book(b) for b in books], "count": len(books)}


@router.get("/price-books/active")
def get_active_price_book(db: Session = Depends(get_db)) -> dict:
    return serialize_price_book(pricing.get_active_price_book(db))


@router.get("/price-books/{price_book_id}")
def get_price_book(price_book_id: str, db: Session = Depends(get_db)) -> dict:
    return serialize_price_book(pricing.get_price_book(db, price_book_id))


@router.post("/price-books/{price_book_id}/activate")
def activate_price_book(price_book_id: str, db: Session = Depends(get_db)) -> dict:
    book = pricing.activate_price_book(db, price_book_id)
    db.commit()
    return serialize_price_book(book)


# ---------------------------------------------------------------------------
# Alerts / overview / maintenance / reconciliation
# ---------------------------------------------------------------------------


@router.get("/alerts")
def list_all_alerts(
    status: str | None = None,
    tenant_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    stmt = select(Alert)
    if status:
        stmt = stmt.where(Alert.status == status)
    if tenant_id:
        stmt = stmt.where(Alert.tenant_id == tenant_id)
    stmt = stmt.order_by(Alert.created_at.desc(), Alert.id.desc()).limit(limit).offset(offset)
    alerts = list(db.scalars(stmt).all())
    return {"items": [serialize_alert(a) for a in alerts], "count": len(alerts)}


@router.post("/alerts/{alert_id}/resolve")
def resolve_alert_endpoint(alert_id: str, db: Session = Depends(get_db)) -> dict:
    alert = resolve_alert(db, alert_id)
    db.commit()
    return serialize_alert(alert)


@router.get("/overview")
def overview(db: Session = Depends(get_db)) -> dict:
    data = billing.admin_overview(db)
    db.commit()
    return data


@router.post("/maintenance/expire-reservations")
def expire_reservations(
    tenant_id: str | None = None, db: Session = Depends(get_db)
) -> dict:
    if tenant_id:
        accounts.get_tenant_or_404(db, tenant_id)
        tenant_ids = [tenant_id]
    else:
        tenant_ids = list(db.scalars(select(Tenant.id)).all())
    expired = sum(billing.expire_stale_reservations(db, tid) for tid in tenant_ids)
    db.commit()
    return {"expired": expired}


@router.get("/reconciliation")
def reconciliation(
    tenant_id: str | None = None, db: Session = Depends(get_db)
) -> dict:
    if tenant_id:
        accounts.get_tenant_or_404(db, tenant_id)
    result = reconcile(db, tenant_id)
    db.rollback()
    return result
