from __future__ import annotations

import hashlib
import re
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import (
    LEDGER_ADJUSTMENT,
    LEDGER_TOPUP,
    TENANT_ACTIVE,
    gen_id,
)
from ..errors import BillingError
from ..models import ApiKey, LedgerEntry, Tenant, Wallet
from ..money import usd_to_nano
from ..schemas import TenantCreate, TenantUpdate
from ..timeutil import utcnow
from .wallet import lock_wallet, record_ledger_entry, refresh_balance_alerts


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:56] or "tenant"


def _slug_exists(session: Session, slug: str) -> bool:
    return (
        session.scalar(select(Tenant.id).where(Tenant.slug == slug).limit(1)) is not None
    )


def _unique_slug(session: Session, name: str) -> str:
    base = _slugify(name)
    if not _slug_exists(session, base):
        return base
    for i in range(2, 10_000):
        candidate = f"{base[:60]}-{i}"
        if not _slug_exists(session, candidate):
            return candidate
    return f"{base[:48]}-{secrets.token_hex(4)}"  # pragma: no cover


def get_tenant_or_404(session: Session, tenant_id: str) -> Tenant:
    tenant = session.get(Tenant, tenant_id)
    if tenant is None:
        raise BillingError("tenant_not_found", "tenant not found", 404)
    return tenant


def get_tenant_by_slug(session: Session, slug: str) -> Tenant | None:
    return session.scalar(select(Tenant).where(Tenant.slug == slug))


def create_api_key(session: Session, tenant: Tenant, name: str = "default") -> tuple[ApiKey, str]:
    raw_key = "sk_bill_" + secrets.token_urlsafe(32)
    key = ApiKey(
        id=gen_id("key"),
        tenant_id=tenant.id,
        name=name,
        key_prefix=raw_key[:16],
        key_hash=hash_api_key(raw_key),
        active=True,
        created_at=utcnow(),
    )
    session.add(key)
    session.flush()
    return key, raw_key


def create_tenant(
    session: Session, payload: TenantCreate
) -> tuple[Tenant, ApiKey | None, str | None]:
    if payload.slug is not None:
        if _slug_exists(session, payload.slug):
            raise BillingError("slug_taken", f"Tenant slug {payload.slug!r} is already in use", 409)
        slug = payload.slug
    else:
        slug = _unique_slug(session, payload.name)

    settings = get_settings()
    if payload.low_balance_threshold_usd is not None:
        threshold_nano: int | None = usd_to_nano(payload.low_balance_threshold_usd)
    else:
        threshold_nano = usd_to_nano(settings.low_balance_default_usd)

    tenant = Tenant(
        id=gen_id("ten"),
        name=payload.name,
        slug=slug,
        status=TENANT_ACTIVE,
        created_at=utcnow(),
    )
    tenant.wallet = Wallet(
        id=gen_id("wal"),
        tenant_id=tenant.id,
        currency=settings.currency,
        balance_nano=0,
        frozen_nano=0,
        credit_limit_nano=usd_to_nano(payload.credit_limit_usd),
        low_balance_threshold_nano=threshold_nano,
        updated_at=utcnow(),
    )
    session.add(tenant)
    session.flush()

    api_key: ApiKey | None = None
    raw_key: str | None = None
    if payload.create_key:
        api_key, raw_key = create_api_key(session, tenant, payload.key_name)
    return tenant, api_key, raw_key


def update_tenant(session: Session, tenant_id: str, payload: TenantUpdate) -> Tenant:
    tenant = get_tenant_or_404(session, tenant_id)
    fields_set = payload.model_fields_set
    if payload.name is not None:
        tenant.name = payload.name
    if payload.status is not None:
        tenant.status = payload.status
    wallet = lock_wallet(session, tenant.id)
    if payload.credit_limit_usd is not None:
        wallet.credit_limit_nano = usd_to_nano(payload.credit_limit_usd)
    if "low_balance_threshold_usd" in fields_set:
        value = payload.low_balance_threshold_usd
        wallet.low_balance_threshold_nano = None if value is None else usd_to_nano(value)
    wallet.updated_at = utcnow()
    session.flush()
    refresh_balance_alerts(session, wallet)
    return tenant


def list_api_keys(session: Session, tenant_id: str) -> list[ApiKey]:
    get_tenant_or_404(session, tenant_id)
    return list(
        session.scalars(
            select(ApiKey).where(ApiKey.tenant_id == tenant_id).order_by(ApiKey.created_at.desc())
        ).all()
    )


def revoke_api_key(session: Session, tenant_id: str, key_id: str) -> ApiKey:
    get_tenant_or_404(session, tenant_id)
    key = session.scalar(
        select(ApiKey).where(ApiKey.id == key_id, ApiKey.tenant_id == tenant_id)
    )
    if key is None:
        raise BillingError("api_key_not_found", "api key not found", 404)
    if key.active:
        key.active = False
        key.revoked_at = utcnow()
        session.flush()
    return key


def authenticate_tenant(session: Session, raw_key: str | None) -> Tenant:
    if not raw_key or not raw_key.startswith("sk_bill_"):
        raise BillingError("invalid_api_key", "Missing or malformed API key", 401)
    key = session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw_key)))
    if key is None or not key.active:
        raise BillingError("invalid_api_key", "Invalid or revoked API key", 401)
    tenant = session.get(Tenant, key.tenant_id)
    if tenant is None:
        raise BillingError("invalid_api_key", "Invalid API key", 401)
    if tenant.status != TENANT_ACTIVE:
        raise BillingError("tenant_suspended", "Tenant is suspended", 403)
    return tenant


def _find_ledger_by_key(session: Session, key: str) -> LedgerEntry | None:
    return session.scalar(select(LedgerEntry).where(LedgerEntry.idempotency_key == key))


def _validate_idempotent_replay(existing: LedgerEntry, amount_nano: int) -> None:
    if existing.amount_nano != amount_nano:
        raise BillingError(
            "idempotency_key_conflict",
            "Idempotency-Key was already used with a different amount",
            409,
            {
                "existing_amount_nano": existing.amount_nano,
                "requested_amount_nano": amount_nano,
            },
        )


def recharge(
    session: Session,
    tenant_id: str,
    amount_nano: int,
    description: str = "manual recharge",
    idempotency_key: str | None = None,
    operator: str = "admin",
) -> tuple[LedgerEntry, Wallet, bool]:
    if amount_nano <= 0:
        raise BillingError("invalid_amount", "recharge amount must be > 0", 422)
    if idempotency_key and len(idempotency_key) > 100:
        raise BillingError("invalid_idempotency_key", "Idempotency-Key must be <= 100 characters", 400)
    tenant = get_tenant_or_404(session, tenant_id)
    wallet = lock_wallet(session, tenant.id)
    key = f"topup:{tenant.id}:{idempotency_key}" if idempotency_key else None
    if key:
        existing = _find_ledger_by_key(session, key)
        if existing is not None:
            _validate_idempotent_replay(existing, amount_nano)
            return existing, wallet, False
    entry, created = record_ledger_entry(
        session,
        wallet,
        entry_type=LEDGER_TOPUP,
        amount_nano=amount_nano,
        description=description,
        reference_type="admin",
        reference_id=operator,
        idempotency_key=key,
        meta={"operator": operator},
    )
    if not created:  # pragma: no cover - 并发下已由唯一约束/串行事务兜住
        _validate_idempotent_replay(entry, amount_nano)
    return entry, wallet, created


def adjust(
    session: Session,
    tenant_id: str,
    amount_nano: int,
    description: str,
    idempotency_key: str | None = None,
    operator: str = "admin",
) -> tuple[LedgerEntry, Wallet, bool]:
    if amount_nano == 0:
        raise BillingError("invalid_amount", "adjustment amount must not be zero", 422)
    if idempotency_key and len(idempotency_key) > 100:
        raise BillingError("invalid_idempotency_key", "Idempotency-Key must be <= 100 characters", 400)
    tenant = get_tenant_or_404(session, tenant_id)
    wallet = lock_wallet(session, tenant.id)
    key = f"adjust:{tenant.id}:{idempotency_key}" if idempotency_key else None
    if key:
        existing = _find_ledger_by_key(session, key)
        if existing is not None:
            _validate_idempotent_replay(existing, amount_nano)
            return existing, wallet, False
    if amount_nano < 0 and wallet.balance_nano + amount_nano < -wallet.credit_limit_nano:
        raise BillingError(
            "adjustment_exceeds_credit_limit",
            "Negative adjustment would exceed the tenant credit limit",
            409,
            {
                "balance_nano": wallet.balance_nano,
                "amount_nano": amount_nano,
                "credit_limit_nano": wallet.credit_limit_nano,
            },
        )
    entry, created = record_ledger_entry(
        session,
        wallet,
        entry_type=LEDGER_ADJUSTMENT,
        amount_nano=amount_nano,
        description=description,
        reference_type="admin",
        reference_id=operator,
        idempotency_key=key,
        meta={"operator": operator},
    )
    return entry, wallet, created
