from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import (
    ALERT_OPEN,
    EVENT_BILLED,
    EVENT_FAILED,
    EVENT_RECEIVED,
    EVENT_REJECTED,
    LEDGER_ADJUSTMENT,
    LEDGER_REFUND,
    LEDGER_TOPUP,
    LEDGER_USAGE,
    PRICE_BOOK_ACTIVE,
    RESERVATION_CAPTURED,
    RESERVATION_EXPIRED,
    RESERVATION_HELD,
    RESERVATION_RELEASED,
    gen_id,
)
from ..errors import BillingError, insufficient_funds
from ..metrics import inc_reservation, inc_usage_event
from ..models import (
    Alert,
    LedgerEntry,
    PriceBook,
    Reservation,
    Tenant,
    UsageEvent,
    Wallet,
)
from ..money import format_usd
from ..schemas import AuthorizeRequest, CaptureRequest, UsageBatchIn, UsageEventIn
from ..serializers import (
    serialize_alert,
    serialize_price_book,
    serialize_tenant,
    serialize_usage_event,
    serialize_wallet,
    wallet_available_nano,
)
from ..timeutil import to_naive_utc, utcnow
from .pricing import RatingResult, estimate_hold, get_active_price_book, rate_quantities
from .wallet import (
    lock_wallet,
    record_insufficient_funds_alert,
    record_ledger_entry,
    refresh_balance_alerts,
)

MAX_PAGE_SIZE = 200


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _page(limit: int, offset: int) -> tuple[int, int]:
    return min(max(int(limit), 1), MAX_PAGE_SIZE), max(int(offset), 0)


def _quantities(input_tokens: int, output_tokens: int, gpu_seconds: int) -> dict[str, int]:
    return {
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "gpu_seconds": int(gpu_seconds or 0),
    }


def _find_event(session: Session, tenant_id: str, event_id: str) -> UsageEvent | None:
    return session.scalar(
        select(UsageEvent).where(
            UsageEvent.tenant_id == tenant_id,
            UsageEvent.event_id == event_id,
        )
    )


def _find_reservation(session: Session, tenant_id: str, reservation_id: str) -> Reservation | None:
    return session.scalar(
        select(Reservation).where(
            Reservation.id == reservation_id,
            Reservation.tenant_id == tenant_id,
        )
    )


def _ledger_meta(event_id: str, rating: RatingResult) -> dict:
    return {
        "event_id": event_id,
        "model": rating.model,
        "price_book_id": rating.price_book_id,
        "price_book_version": rating.price_book_version,
        "lines": [line.to_dict() for line in rating.lines],
    }


# ---------------------------------------------------------------------------
# Reservation lifecycle: authorize (freeze) / capture / release / expire
# ---------------------------------------------------------------------------


def expire_stale_reservations(
    session: Session, tenant_id: str, now: datetime | None = None
) -> int:
    """释放已过期的预授权冻结。幂等、可重复调用。"""
    now = now or utcnow()
    wallet = lock_wallet(session, tenant_id)
    stale = session.scalars(
        select(Reservation)
        .where(
            Reservation.tenant_id == tenant_id,
            Reservation.status == RESERVATION_HELD,
            Reservation.expires_at <= now,
        )
        .with_for_update()
    ).all()
    if not stale:
        return 0
    total = sum(r.amount_nano for r in stale)
    if total > wallet.frozen_nano:
        raise BillingError(
            "ledger_inconsistent",
            "Frozen balance is less than the sum of expired holds",
            500,
            {"frozen_nano": wallet.frozen_nano, "expired_total_nano": total},
        )
    for reservation in stale:
        reservation.status = RESERVATION_EXPIRED
        reservation.updated_at = now
        inc_reservation("expired")
    wallet.frozen_nano -= total
    wallet.updated_at = now
    session.flush()
    refresh_balance_alerts(session, wallet, now)
    return len(stale)


def authorize(
    session: Session,
    tenant: Tenant,
    payload: AuthorizeRequest,
    request_key: str | None = None,
) -> tuple[Reservation, Wallet, bool]:
    """预授权：按当前有效价目表估算费用并冻结额度。

    幂等：相同 Idempotency-Key（request_key）重复请求返回同一 Reservation，不重复冻结。
    """
    settings = get_settings()
    now = utcnow()
    key = (request_key or "").strip() or None
    if key is not None and len(key) > 128:
        raise BillingError("invalid_request_key", "Idempotency-Key must be <= 128 characters", 400)

    if key is not None:
        existing = session.scalar(
            select(Reservation).where(
                Reservation.tenant_id == tenant.id,
                Reservation.request_key == key,
            )
        )
        if existing is not None:
            if existing.model != payload.model:
                raise BillingError(
                    "idempotency_key_conflict",
                    "Idempotency-Key was already used for a different model",
                    409,
                    {"existing_model": existing.model, "requested_model": payload.model},
                )
            return existing, lock_wallet(session, tenant.id), True

    expire_stale_reservations(session, tenant.id, now)
    book = get_active_price_book(session)
    estimate = estimate_hold(
        session,
        book,
        payload.model,
        input_tokens=payload.input_tokens,
        max_output_tokens=payload.max_output_tokens,
        gpu_seconds=payload.gpu_seconds,
        settings=settings,
    )
    wallet = lock_wallet(session, tenant.id)
    available = wallet_available_nano(wallet)
    if estimate.amount_nano > available:
        record_insufficient_funds_alert(session, wallet, estimate.amount_nano)
        error = insufficient_funds(available, estimate.amount_nano)
        error.details.update(
            {"model": payload.model, "price_book_version": book.version, "estimate": estimate.rating.to_dict()}
        )
        raise error

    ttl = payload.ttl_seconds or settings.reservation_ttl_seconds
    reservation = Reservation(
        id=gen_id("res"),
        tenant_id=tenant.id,
        wallet_id=wallet.id,
        price_book_id=book.id,
        price_book_version=book.version,
        model=payload.model,
        amount_nano=estimate.amount_nano,
        status=RESERVATION_HELD,
        request_key=key,
        estimated_input_tokens=estimate.input_tokens,
        max_output_tokens=estimate.max_output_tokens,
        estimated_gpu_seconds=estimate.gpu_seconds,
        expires_at=now + timedelta(seconds=ttl),
        created_at=now,
        updated_at=now,
    )
    session.add(reservation)
    wallet.frozen_nano += estimate.amount_nano
    wallet.updated_at = now
    session.flush()
    refresh_balance_alerts(session, wallet, now)
    inc_reservation("held")
    return reservation, wallet, False


def release_reservation(
    session: Session, tenant: Tenant, reservation_id: str
) -> tuple[Reservation, Wallet, bool]:
    """释放预授权。已释放 / 已过期视为幂等重放；已捕获不可释放。"""
    now = utcnow()
    expire_stale_reservations(session, tenant.id, now)
    reservation = _find_reservation(session, tenant.id, reservation_id)
    if reservation is None:
        raise BillingError("reservation_not_found", "reservation not found", 404)
    wallet = lock_wallet(session, tenant.id)
    if reservation.status in (RESERVATION_RELEASED, RESERVATION_EXPIRED):
        return reservation, wallet, True
    if reservation.status == RESERVATION_CAPTURED:
        raise BillingError(
            "reservation_already_captured",
            "Captured reservation cannot be released",
            409,
        )
    if wallet.frozen_nano < reservation.amount_nano:
        raise BillingError("ledger_inconsistent", "Frozen balance invariant violated", 500)
    wallet.frozen_nano -= reservation.amount_nano
    reservation.status = RESERVATION_RELEASED
    reservation.updated_at = now
    wallet.updated_at = now
    session.flush()
    refresh_balance_alerts(session, wallet, now)
    inc_reservation("released")
    return reservation, wallet, False


def _settle_reserved_usage(
    session: Session,
    tenant: Tenant,
    wallet: Wallet,
    reservation: Reservation,
    event: UsageEvent,
    quantities: dict[str, int],
    *,
    occurred_at: datetime,
    meta: dict,
    now: datetime,
) -> UsageEvent:
    """按预授权时锁定的价目表版本结算实际用量并扣款。

    - 预授权仍 held：释放冻结，按实际费用扣款；
    - 预授权已过期：仍按当时价目表扣款（已交付服务不能因预授权超时而丢失计费），
      允许余额透支并触发透支 / 低余额告警。
    """
    if reservation.status not in (RESERVATION_HELD, RESERVATION_EXPIRED):
        raise BillingError(
            "reservation_not_capturable",
            f"Reservation is {reservation.status} and cannot be captured",
            409,
        )
    book = session.get(PriceBook, reservation.price_book_id)
    if book is None:
        raise BillingError("price_book_not_found", "Reservation price book is missing", 500)
    rating = rate_quantities(session, book, reservation.model, quantities)
    amount = rating.amount_nano

    if reservation.status == RESERVATION_HELD:
        if wallet.frozen_nano < reservation.amount_nano:
            raise BillingError("ledger_inconsistent", "Frozen balance invariant violated", 500)
        wallet.frozen_nano -= reservation.amount_nano
    reservation.actual_amount_nano = amount
    reservation.status = RESERVATION_CAPTURED
    reservation.updated_at = now
    inc_reservation("captured")

    event.model = reservation.model
    event.input_tokens = quantities.get("input_tokens", 0)
    event.output_tokens = quantities.get("output_tokens", 0)
    event.gpu_seconds = quantities.get("gpu_seconds", 0)
    event.price_book_id = book.id
    event.price_book_version = book.version
    event.amount_nano = amount
    event.reservation_id = reservation.id
    event.occurred_at = occurred_at
    event.meta = meta or {}
    event.error = None
    wallet.updated_at = now

    entry, created = record_ledger_entry(
        session,
        wallet,
        entry_type=LEDGER_USAGE,
        amount_nano=-amount,
        description=f"Usage charge: {reservation.model} (event {event.event_id})",
        reference_type="reservation",
        reference_id=reservation.id,
        idempotency_key=f"usage:{tenant.id}:{event.event_id}",
        meta=_ledger_meta(event.event_id, rating),
        now=now,
    )
    if not created:  # pragma: no cover - 数据不一致保护
        raise BillingError(
            "duplicate_ledger_key",
            "A ledger entry already exists for this usage event",
            500,
        )
    event.status = EVENT_BILLED
    event.processed_at = now
    event.ledger_entry_id = entry.id
    reservation.usage_event_id = event.id
    session.flush()
    refresh_balance_alerts(session, wallet, now)
    inc_usage_event("billed", "reservation")
    return event


def capture_reservation(
    session: Session,
    tenant: Tenant,
    reservation_id: str,
    payload: CaptureRequest,
) -> tuple[UsageEvent, Reservation, Wallet, bool]:
    """捕获预授权：按实际用量结算。重复捕获幂等返回首次结果。"""
    now = utcnow()
    expire_stale_reservations(session, tenant.id, now)
    reservation = _find_reservation(session, tenant.id, reservation_id)
    if reservation is None:
        raise BillingError("reservation_not_found", "reservation not found", 404)
    wallet = lock_wallet(session, tenant.id)

    if reservation.status == RESERVATION_CAPTURED:
        linked = (
            session.get(UsageEvent, reservation.usage_event_id)
            if reservation.usage_event_id
            else None
        )
        if linked is not None:
            if payload.event_id and payload.event_id != linked.event_id:
                raise BillingError(
                    "reservation_already_captured",
                    "Reservation was already captured with another usage event",
                    409,
                    {"usage_event_id": linked.event_id},
                )
            return linked, reservation, wallet, True
        raise BillingError("reservation_already_captured", "Reservation was already captured", 409)
    if reservation.status == RESERVATION_RELEASED:
        raise BillingError(
            "reservation_released",
            "Released reservation cannot be captured",
            409,
        )

    event_id = payload.event_id or f"capture:{reservation.id}"
    occurred_at = to_naive_utc(payload.occurred_at) or now
    quantities = _quantities(payload.input_tokens, payload.output_tokens, payload.gpu_seconds)

    existing = _find_event(session, tenant.id, event_id)
    if existing is not None and existing.status == EVENT_BILLED:
        raise BillingError(
            "duplicate_event_id",
            "event_id is already used by another billed usage event",
            409,
            {"event_id": event_id},
        )
    if existing is not None:
        event = existing
        event.source = "reservation"
        event.status = EVENT_RECEIVED
        event.error = None
        event.processed_at = None
        event.ledger_entry_id = None
        event.amount_nano = 0
        event.price_book_id = None
        event.price_book_version = None
        event.reservation_id = reservation.id
    else:
        event = UsageEvent(
            id=gen_id("uev"),
            tenant_id=tenant.id,
            event_id=event_id,
            source="reservation",
            status=EVENT_RECEIVED,
            model=reservation.model,
            reservation_id=reservation.id,
            occurred_at=occurred_at,
            created_at=now,
            meta=payload.metadata or {},
        )
        session.add(event)
    session.flush()

    settled = _settle_reserved_usage(
        session,
        tenant,
        wallet,
        reservation,
        event,
        quantities,
        occurred_at=occurred_at,
        meta=payload.metadata or {},
        now=now,
    )
    return settled, reservation, wallet, False


# ---------------------------------------------------------------------------
# Usage event ingestion (idempotent, batch)
# ---------------------------------------------------------------------------


def _ingest_reserved_event(
    session: Session, tenant: Tenant, payload: UsageEventIn
) -> tuple[UsageEvent, bool]:
    now = utcnow()
    occurred_at = to_naive_utc(payload.occurred_at) or now
    existing = _find_event(session, tenant.id, payload.event_id)
    if existing is not None and existing.status == EVENT_BILLED:
        inc_usage_event("duplicate", "reservation")
        return existing, True

    if existing is not None:
        event = existing
        event.source = "api"
        event.status = EVENT_RECEIVED
        event.error = None
        event.processed_at = None
        event.ledger_entry_id = None
        event.amount_nano = 0
        event.price_book_id = None
        event.price_book_version = None
        event.model = payload.model
        event.input_tokens = payload.input_tokens
        event.output_tokens = payload.output_tokens
        event.gpu_seconds = payload.gpu_seconds
        event.reservation_id = payload.reservation_id
        event.occurred_at = occurred_at
        event.meta = payload.metadata or {}
    else:
        event = UsageEvent(
            id=gen_id("uev"),
            tenant_id=tenant.id,
            event_id=payload.event_id,
            source="api",
            status=EVENT_RECEIVED,
            model=payload.model,
            input_tokens=payload.input_tokens,
            output_tokens=payload.output_tokens,
            gpu_seconds=payload.gpu_seconds,
            reservation_id=payload.reservation_id,
            occurred_at=occurred_at,
            created_at=now,
            meta=payload.metadata or {},
        )
        session.add(event)
    session.flush()

    try:
        expire_stale_reservations(session, tenant.id, now)
        reservation = _find_reservation(session, tenant.id, payload.reservation_id or "")
        if reservation is None:
            raise BillingError("reservation_not_found", "reservation not found", 404)
        if payload.model != reservation.model:
            raise BillingError(
                "model_mismatch",
                "Usage event model does not match the reserved model",
                409,
                {"reserved_model": reservation.model, "usage_model": payload.model},
            )
        wallet = lock_wallet(session, tenant.id)
        if reservation.status == RESERVATION_CAPTURED:
            raise BillingError(
                "reservation_already_captured",
                "Reservation was already captured",
                409,
                {"usage_event_id": reservation.usage_event_id},
            )
        if reservation.status == RESERVATION_RELEASED:
            raise BillingError(
                "reservation_released",
                "Released reservation cannot be captured",
                409,
            )
        settled = _settle_reserved_usage(
            session,
            tenant,
            wallet,
            reservation,
            event,
            _quantities(payload.input_tokens, payload.output_tokens, payload.gpu_seconds),
            occurred_at=occurred_at,
            meta=payload.metadata or {},
            now=now,
        )
        return settled, False
    except BillingError as exc:
        event.status = EVENT_REJECTED if exc.code == "insufficient_funds" else EVENT_FAILED
        event.error = exc.code
        event.processed_at = utcnow()
        session.flush()
        inc_usage_event(event.status, "reservation")
        return event, False


def _ingest_direct_event(
    session: Session, tenant: Tenant, payload: UsageEventIn
) -> tuple[UsageEvent, bool]:
    now = utcnow()
    occurred_at = to_naive_utc(payload.occurred_at) or now
    existing = _find_event(session, tenant.id, payload.event_id)
    if existing is not None and existing.status == EVENT_BILLED:
        inc_usage_event("duplicate", "direct")
        return existing, True

    if existing is not None:
        event = existing
        event.source = "api"
        event.status = EVENT_RECEIVED
        event.error = None
        event.processed_at = None
        event.ledger_entry_id = None
        event.amount_nano = 0
        event.price_book_id = None
        event.price_book_version = None
        event.model = payload.model
        event.input_tokens = payload.input_tokens
        event.output_tokens = payload.output_tokens
        event.gpu_seconds = payload.gpu_seconds
        event.reservation_id = None
        event.occurred_at = occurred_at
        event.meta = payload.metadata or {}
    else:
        event = UsageEvent(
            id=gen_id("uev"),
            tenant_id=tenant.id,
            event_id=payload.event_id,
            source="api",
            status=EVENT_RECEIVED,
            model=payload.model,
            input_tokens=payload.input_tokens,
            output_tokens=payload.output_tokens,
            gpu_seconds=payload.gpu_seconds,
            reservation_id=None,
            occurred_at=occurred_at,
            created_at=now,
            meta=payload.metadata or {},
        )
        session.add(event)
    session.flush()

    try:
        book = get_active_price_book(session)
        quantities = _quantities(
            payload.input_tokens, payload.output_tokens, payload.gpu_seconds
        )
        rating = rate_quantities(session, book, payload.model, quantities)
        event.price_book_id = book.id
        event.price_book_version = book.version
        event.amount_nano = rating.amount_nano
        expire_stale_reservations(session, tenant.id, now)
        wallet = lock_wallet(session, tenant.id)
        available = wallet_available_nano(wallet)
        if rating.amount_nano > 0 and available < rating.amount_nano:
            record_insufficient_funds_alert(session, wallet, rating.amount_nano)
            event.status = EVENT_REJECTED
            event.error = "insufficient_funds"
            event.processed_at = now
            session.flush()
            inc_usage_event("rejected", "direct")
            return event, False

        entry, created = record_ledger_entry(
            session,
            wallet,
            entry_type=LEDGER_USAGE,
            amount_nano=-rating.amount_nano,
            description=f"Usage charge: {payload.model} (event {payload.event_id})",
            reference_type="usage_event",
            reference_id=event.id,
            idempotency_key=f"usage:{tenant.id}:{event.event_id}",
            meta=_ledger_meta(event.event_id, rating),
            now=now,
        )
        if not created:  # pragma: no cover - 数据不一致保护
            raise BillingError(
                "duplicate_ledger_key",
                "A ledger entry already exists for this usage event",
                500,
            )
        event.status = EVENT_BILLED
        event.error = None
        event.processed_at = now
        event.ledger_entry_id = entry.id
        session.flush()
        inc_usage_event("billed", "direct")
        return event, False
    except BillingError as exc:
        event.status = EVENT_REJECTED if exc.code == "insufficient_funds" else EVENT_FAILED
        event.error = exc.code
        event.processed_at = utcnow()
        session.flush()
        inc_usage_event(event.status, "direct")
        return event, False


def ingest_usage_events(
    session: Session, tenant: Tenant, batch: UsageBatchIn
) -> list[tuple[UsageEvent, bool]]:
    """批量入账。每个事件独立返回结果；重复 event_id 返回首次结果（duplicate=True）。"""
    results: list[tuple[UsageEvent, bool]] = []
    for item in batch.events:
        if item.reservation_id:
            results.append(_ingest_reserved_event(session, tenant, item))
        else:
            results.append(_ingest_direct_event(session, tenant, item))
    return results


# ---------------------------------------------------------------------------
# Read models / listing / statement
# ---------------------------------------------------------------------------


def get_wallet_summary(session: Session, tenant: Tenant) -> Wallet:
    expire_stale_reservations(session, tenant.id)
    return lock_wallet(session, tenant.id)


def list_reservations(
    session: Session,
    tenant_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Reservation]:
    limit, offset = _page(limit, offset)
    stmt = select(Reservation).where(Reservation.tenant_id == tenant_id)
    if status:
        stmt = stmt.where(Reservation.status == status)
    stmt = stmt.order_by(Reservation.created_at.desc(), Reservation.id.desc()).limit(limit).offset(offset)
    return list(session.scalars(stmt).all())


def get_reservation(session: Session, tenant_id: str, reservation_id: str) -> Reservation:
    expire_stale_reservations(session, tenant_id)
    reservation = _find_reservation(session, tenant_id, reservation_id)
    if reservation is None:
        raise BillingError("reservation_not_found", "reservation not found", 404)
    return reservation


def list_usage_events(
    session: Session,
    tenant_id: str,
    *,
    status: str | None = None,
    model: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[UsageEvent]:
    limit, offset = _page(limit, offset)
    stmt = select(UsageEvent).where(UsageEvent.tenant_id == tenant_id)
    if status:
        stmt = stmt.where(UsageEvent.status == status)
    if model:
        stmt = stmt.where(UsageEvent.model == model)
    if start is not None:
        stmt = stmt.where(UsageEvent.occurred_at >= to_naive_utc(start))
    if end is not None:
        stmt = stmt.where(UsageEvent.occurred_at <= to_naive_utc(end))
    stmt = stmt.order_by(UsageEvent.occurred_at.desc(), UsageEvent.id.desc()).limit(limit).offset(offset)
    return list(session.scalars(stmt).all())


def list_ledger_entries(
    session: Session,
    tenant_id: str,
    *,
    entry_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[LedgerEntry]:
    limit, offset = _page(limit, offset)
    stmt = select(LedgerEntry).where(LedgerEntry.tenant_id == tenant_id)
    if entry_type:
        stmt = stmt.where(LedgerEntry.entry_type == entry_type)
    stmt = stmt.order_by(LedgerEntry.created_at.desc(), LedgerEntry.id.desc()).limit(limit).offset(offset)
    return list(session.scalars(stmt).all())


def list_alerts(
    session: Session,
    tenant_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Alert]:
    limit, offset = _page(limit, offset)
    stmt = select(Alert).where(Alert.tenant_id == tenant_id)
    if status:
        stmt = stmt.where(Alert.status == status)
    stmt = stmt.order_by(Alert.created_at.desc(), Alert.id.desc()).limit(limit).offset(offset)
    return list(session.scalars(stmt).all())


def build_statement(
    session: Session,
    tenant: Tenant,
    start: datetime | None = None,
    end: datetime | None = None,
) -> dict:
    """对账单：期间内按模型汇总的已计费用量 + 账本资金变动 + 当前钱包。"""
    end_dt = to_naive_utc(end) or utcnow()
    start_dt = to_naive_utc(start) or (end_dt - timedelta(days=30))
    if start_dt > end_dt:
        raise BillingError("invalid_time_range", "start must be <= end", 422)

    wallet = session.scalar(select(Wallet).where(Wallet.tenant_id == tenant.id))
    if wallet is None:  # pragma: no cover
        raise BillingError("wallet_not_found", "wallet not found", 404)

    usage_rows = session.execute(
        select(
            UsageEvent.model,
            func.coalesce(func.sum(UsageEvent.amount_nano), 0),
            func.count(UsageEvent.id),
        )
        .where(
            UsageEvent.tenant_id == tenant.id,
            UsageEvent.status == EVENT_BILLED,
            UsageEvent.occurred_at >= start_dt,
            UsageEvent.occurred_at <= end_dt,
        )
        .group_by(UsageEvent.model)
        .order_by(func.sum(UsageEvent.amount_nano).desc())
    ).all()
    by_model = []
    usage_total = 0
    usage_events = 0
    for model, amount, count in usage_rows:
        amount_int = int(amount or 0)
        count_int = int(count or 0)
        usage_total += amount_int
        usage_events += count_int
        by_model.append(
            {
                "model": model,
                "amount_nano": amount_int,
                "amount_usd": format_usd(amount_int),
                "events": count_int,
            }
        )

    ledger_rows = session.execute(
        select(LedgerEntry.entry_type, func.coalesce(func.sum(LedgerEntry.amount_nano), 0))
        .where(
            LedgerEntry.tenant_id == tenant.id,
            LedgerEntry.created_at >= start_dt,
            LedgerEntry.created_at <= end_dt,
        )
        .group_by(LedgerEntry.entry_type)
    ).all()
    ledger_totals = {entry_type: int(amount or 0) for entry_type, amount in ledger_rows}
    topup_total = ledger_totals.get(LEDGER_TOPUP, 0)
    adjustment_total = ledger_totals.get(LEDGER_ADJUSTMENT, 0) + ledger_totals.get(LEDGER_REFUND, 0)
    ledger_usage_total = ledger_totals.get(LEDGER_USAGE, 0)
    net_change = sum(ledger_totals.values())

    return {
        "tenant_id": tenant.id,
        "tenant_slug": tenant.slug,
        "currency": wallet.currency,
        "period": {"start": start_dt.isoformat() + "Z", "end": end_dt.isoformat() + "Z"},
        "usage": {
            "total_nano": usage_total,
            "total_usd": format_usd(usage_total),
            "events": usage_events,
            "by_model": by_model,
        },
        "ledger": {
            "topup_nano": topup_total,
            "topup_usd": format_usd(topup_total),
            "usage_charge_nano": -ledger_usage_total,
            "usage_charge_usd": format_usd(-ledger_usage_total),
            "adjustment_nano": adjustment_total,
            "adjustment_usd": format_usd(adjustment_total),
            "net_change_nano": net_change,
            "net_change_usd": format_usd(net_change),
        },
        "wallet": serialize_wallet(wallet),
    }


def admin_overview(session: Session) -> dict:
    """管理面板聚合数据：租户、钱包、有效价目表、24h 用量、告警与最近事件。"""
    now = utcnow()
    tenant_ids = list(session.scalars(select(Tenant.id)).all())
    for tenant_id in tenant_ids:
        expire_stale_reservations(session, tenant_id, now)

    tenants = list(session.scalars(select(Tenant).order_by(Tenant.created_at.desc())).all())
    total_balance = 0
    total_frozen = 0
    total_credit = 0
    total_available = 0
    tenant_items = []
    for tenant in tenants:
        wallet = tenant.wallet
        item = serialize_tenant(tenant)
        tenant_items.append(item)
        if wallet is not None:
            total_balance += wallet.balance_nano
            total_frozen += wallet.frozen_nano
            total_credit += wallet.credit_limit_nano
            total_available += wallet_available_nano(wallet)

    book = session.scalar(
        select(PriceBook)
        .where(PriceBook.status == PRICE_BOOK_ACTIVE)
        .order_by(PriceBook.version.desc())
        .limit(1)
    )
    open_alert_count = int(
        session.scalar(select(func.count(Alert.id)).where(Alert.status == ALERT_OPEN)) or 0
    )
    since = now - timedelta(hours=24)
    usage_24h_amount, usage_24h_count = session.execute(
        select(
            func.coalesce(func.sum(UsageEvent.amount_nano), 0),
            func.count(UsageEvent.id),
        ).where(UsageEvent.status == EVENT_BILLED, UsageEvent.occurred_at >= since)
    ).one()
    recent_alerts = list(
        session.scalars(select(Alert).order_by(Alert.created_at.desc()).limit(10)).all()
    )
    recent_usage = list(
        session.scalars(
            select(UsageEvent).order_by(UsageEvent.occurred_at.desc()).limit(10)
        ).all()
    )
    return {
        "generated_at": now.isoformat() + "Z",
        "totals": {
            "tenants": len(tenants),
            "active_tenants": sum(1 for t in tenants if t.status == "active"),
            "balance_nano": total_balance,
            "balance_usd": format_usd(total_balance),
            "frozen_nano": total_frozen,
            "frozen_usd": format_usd(total_frozen),
            "credit_limit_nano": total_credit,
            "credit_limit_usd": format_usd(total_credit),
            "available_nano": total_available,
            "available_usd": format_usd(total_available),
            "open_alerts": open_alert_count,
        },
        "usage_24h": {
            "events": int(usage_24h_count or 0),
            "amount_nano": int(usage_24h_amount or 0),
            "amount_usd": format_usd(int(usage_24h_amount or 0)),
        },
        "active_price_book": serialize_price_book(book) if book is not None else None,
        "tenants": tenant_items,
        "recent_alerts": [serialize_alert(a) for a in recent_alerts],
        "recent_usage": [serialize_usage_event(e) for e in recent_usage],
    }
