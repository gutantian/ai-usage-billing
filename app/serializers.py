from __future__ import annotations

from .models import Alert, ApiKey, LedgerEntry, PriceBook, PriceItem, Reservation, Tenant, UsageEvent, Wallet
from .money import format_usd
from .timeutil import iso_utc


def wallet_available_nano(wallet: Wallet) -> int:
    return wallet.balance_nano + wallet.credit_limit_nano - wallet.frozen_nano


def serialize_wallet(wallet: Wallet) -> dict:
    available = wallet_available_nano(wallet)
    return {
        "tenant_id": wallet.tenant_id,
        "currency": wallet.currency,
        "balance_nano": wallet.balance_nano,
        "balance_usd": format_usd(wallet.balance_nano),
        "frozen_nano": wallet.frozen_nano,
        "frozen_usd": format_usd(wallet.frozen_nano),
        "credit_limit_nano": wallet.credit_limit_nano,
        "credit_limit_usd": format_usd(wallet.credit_limit_nano),
        "available_nano": available,
        "available_usd": format_usd(available),
        "low_balance_threshold_nano": wallet.low_balance_threshold_nano,
        "low_balance_threshold_usd": (
            format_usd(wallet.low_balance_threshold_nano)
            if wallet.low_balance_threshold_nano is not None
            else None
        ),
        "updated_at": iso_utc(wallet.updated_at),
    }


def serialize_tenant(tenant: Tenant, *, include_wallet: bool = True) -> dict:
    data = {
        "id": tenant.id,
        "name": tenant.name,
        "slug": tenant.slug,
        "status": tenant.status,
        "created_at": iso_utc(tenant.created_at),
    }
    if include_wallet and tenant.wallet is not None:
        data["wallet"] = serialize_wallet(tenant.wallet)
    return data


def serialize_api_key(key: ApiKey) -> dict:
    return {
        "id": key.id,
        "tenant_id": key.tenant_id,
        "name": key.name,
        "key_prefix": key.key_prefix,
        "active": key.active,
        "created_at": iso_utc(key.created_at),
        "revoked_at": iso_utc(key.revoked_at),
    }


def serialize_price_item(item: PriceItem) -> dict:
    return {
        "id": item.id,
        "model": item.model,
        "meter": item.meter,
        "unit_quantity": item.unit_quantity,
        "unit_price_nano": item.unit_price_nano,
        # 每 unit_quantity 个单位的价格（USD）
        "price_usd": format_usd(item.unit_price_nano),
    }


def serialize_price_book(book: PriceBook) -> dict:
    return {
        "id": book.id,
        "version": book.version,
        "name": book.name,
        "note": book.note,
        "status": book.status,
        "created_at": iso_utc(book.created_at),
        "activated_at": iso_utc(book.activated_at),
        "items": [serialize_price_item(i) for i in book.items],
    }


def serialize_reservation(r: Reservation) -> dict:
    return {
        "id": r.id,
        "tenant_id": r.tenant_id,
        "model": r.model,
        "status": r.status,
        "amount_nano": r.amount_nano,
        "amount_usd": format_usd(r.amount_nano),
        "actual_amount_nano": r.actual_amount_nano,
        "actual_amount_usd": (
            format_usd(r.actual_amount_nano) if r.actual_amount_nano is not None else None
        ),
        "price_book_id": r.price_book_id,
        "price_book_version": r.price_book_version,
        "request_key": r.request_key,
        "estimated_input_tokens": r.estimated_input_tokens,
        "max_output_tokens": r.max_output_tokens,
        "estimated_gpu_seconds": r.estimated_gpu_seconds,
        "usage_event_id": r.usage_event_id,
        "expires_at": iso_utc(r.expires_at),
        "created_at": iso_utc(r.created_at),
        "updated_at": iso_utc(r.updated_at),
    }


def serialize_usage_event(e: UsageEvent) -> dict:
    return {
        "id": e.id,
        "event_id": e.event_id,
        "status": e.status,
        "source": e.source,
        "model": e.model,
        "input_tokens": e.input_tokens,
        "output_tokens": e.output_tokens,
        "gpu_seconds": e.gpu_seconds,
        "amount_nano": e.amount_nano,
        "amount_usd": format_usd(e.amount_nano),
        "price_book_id": e.price_book_id,
        "price_book_version": e.price_book_version,
        "reservation_id": e.reservation_id,
        "ledger_entry_id": e.ledger_entry_id,
        "error": e.error,
        "occurred_at": iso_utc(e.occurred_at),
        "processed_at": iso_utc(e.processed_at),
        "created_at": iso_utc(e.created_at),
        "metadata": e.meta or {},
    }


def serialize_ledger_entry(entry: LedgerEntry) -> dict:
    return {
        "id": entry.id,
        "wallet_id": entry.wallet_id,
        "tenant_id": entry.tenant_id,
        "entry_type": entry.entry_type,
        "amount_nano": entry.amount_nano,
        "amount_usd": format_usd(entry.amount_nano),
        "balance_after_nano": entry.balance_after_nano,
        "balance_after_usd": format_usd(entry.balance_after_nano),
        "currency": entry.currency,
        "reference_type": entry.reference_type,
        "reference_id": entry.reference_id,
        "idempotency_key": entry.idempotency_key,
        "description": entry.description,
        "metadata": entry.meta or {},
        "created_at": iso_utc(entry.created_at),
    }


def serialize_alert(alert: Alert) -> dict:
    return {
        "id": alert.id,
        "tenant_id": alert.tenant_id,
        "type": alert.type,
        "status": alert.status,
        "message": alert.message,
        "available_nano": alert.available_nano,
        "available_usd": (
            format_usd(alert.available_nano) if alert.available_nano is not None else None
        ),
        "threshold_nano": alert.threshold_nano,
        "threshold_usd": (
            format_usd(alert.threshold_nano) if alert.threshold_nano is not None else None
        ),
        "metadata": alert.meta or {},
        "created_at": iso_utc(alert.created_at),
        "resolved_at": iso_utc(alert.resolved_at),
    }
