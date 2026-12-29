from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import require_tenant
from ..errors import BillingError
from ..models import Tenant
from ..schemas import AuthorizeRequest, CaptureRequest, UsageBatchIn
from ..serializers import (
    serialize_alert,
    serialize_ledger_entry,
    serialize_price_book,
    serialize_reservation,
    serialize_usage_event,
    serialize_wallet,
)
from ..services import billing, pricing

router = APIRouter(prefix="/v1", tags=["tenant-runtime"])


# ---------------------------------------------------------------------------
# Wallet & price catalog
# ---------------------------------------------------------------------------


@router.get("/billing/balance")
def get_balance(
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    wallet = billing.get_wallet_summary(db, tenant)
    db.commit()
    return serialize_wallet(wallet)


@router.get("/billing/prices")
def get_prices(
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    return serialize_price_book(pricing.get_active_price_book(db))


# ---------------------------------------------------------------------------
# Pre-authorization flow: authorize -> capture / release
# ---------------------------------------------------------------------------


@router.post("/billing/authorize")
def authorize(
    payload: AuthorizeRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    try:
        reservation, wallet, replay = billing.authorize(
            db, tenant, payload, request_key=idempotency_key
        )
    except BillingError:
        # 余额不足拦截等场景需要保留已写入的预警/过期释放结果
        db.commit()
        raise
    db.commit()
    return {
        "reservation": serialize_reservation(reservation),
        "wallet": serialize_wallet(wallet),
        "idempotent_replay": replay,
    }


@router.post("/billing/reservations/{reservation_id}/capture")
def capture(
    reservation_id: str,
    payload: CaptureRequest,
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    event, reservation, wallet, replay = billing.capture_reservation(
        db, tenant, reservation_id, payload
    )
    db.commit()
    return {
        "reservation": serialize_reservation(reservation),
        "usage": serialize_usage_event(event),
        "wallet": serialize_wallet(wallet),
        "idempotent_replay": replay,
    }


@router.post("/billing/reservations/{reservation_id}/release")
def release(
    reservation_id: str,
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    reservation, wallet, replay = billing.release_reservation(db, tenant, reservation_id)
    db.commit()
    return {
        "reservation": serialize_reservation(reservation),
        "wallet": serialize_wallet(wallet),
        "idempotent_replay": replay,
    }


@router.get("/billing/reservations")
def list_reservations(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    billing.expire_stale_reservations(db, tenant.id)
    reservations = billing.list_reservations(
        db, tenant.id, status=status, limit=limit, offset=offset
    )
    db.commit()
    return {"items": [serialize_reservation(r) for r in reservations], "count": len(reservations)}


@router.get("/billing/reservations/{reservation_id}")
def get_reservation(
    reservation_id: str,
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    reservation = billing.get_reservation(db, tenant.id, reservation_id)
    db.commit()
    return serialize_reservation(reservation)


# ---------------------------------------------------------------------------
# Usage event ingestion (idempotent batch)
# ---------------------------------------------------------------------------


@router.post("/usage/events")
def ingest_usage_events(
    payload: UsageBatchIn,
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    results = billing.ingest_usage_events(db, tenant, payload)
    db.commit()
    items = []
    summary = {"total": len(results), "billed": 0, "duplicate": 0, "rejected": 0, "failed": 0}
    for event, duplicate in results:
        items.append({"event": serialize_usage_event(event), "duplicate": duplicate})
        if duplicate:
            summary["duplicate"] += 1
        elif event.status == "billed":
            summary["billed"] += 1
        elif event.status == "rejected":
            summary["rejected"] += 1
        else:
            summary["failed"] += 1
    return {"results": items, "summary": summary}


# ---------------------------------------------------------------------------
# Tenant-scoped reads
# ---------------------------------------------------------------------------


@router.get("/billing/usage")
def list_usage(
    status: str | None = None,
    model: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    events = billing.list_usage_events(
        db, tenant.id, status=status, model=model, limit=limit, offset=offset
    )
    return {"items": [serialize_usage_event(e) for e in events], "count": len(events)}


@router.get("/billing/ledger")
def list_ledger(
    entry_type: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    entries = billing.list_ledger_entries(
        db, tenant.id, entry_type=entry_type, limit=limit, offset=offset
    )
    return {"items": [serialize_ledger_entry(e) for e in entries], "count": len(entries)}


@router.get("/billing/alerts")
def list_alerts(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    alerts = billing.list_alerts(db, tenant.id, status=status, limit=limit, offset=offset)
    return {"items": [serialize_alert(a) for a in alerts], "count": len(alerts)}


@router.get("/billing/statement")
def statement(
    start: datetime | None = None,
    end: datetime | None = None,
    tenant: Tenant = Depends(require_tenant),
    db: Session = Depends(get_db),
) -> dict:
    billing.expire_stale_reservations(db, tenant.id)
    result = billing.build_statement(db, tenant, start, end)
    db.commit()
    return result
