from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..constants import (
    ALERT_INSUFFICIENT_FUNDS,
    ALERT_LOW_BALANCE,
    ALERT_OPEN,
    ALERT_OVERDRAFT,
    ALERT_RESOLVED,
    gen_id,
)
from ..errors import BillingError
from ..models import Alert, LedgerEntry, Wallet
from ..money import format_usd
from ..serializers import wallet_available_nano
from ..timeutil import utcnow


def lock_wallet(session: Session, tenant_id: str) -> Wallet:
    wallet = session.scalar(
        select(Wallet).where(Wallet.tenant_id == tenant_id).with_for_update()
    )
    if wallet is None:
        raise BillingError("wallet_not_found", "wallet not found for tenant", 404)
    return wallet


def _first_open_alert(session: Session, tenant_id: str, alert_type: str) -> Alert | None:
    return session.scalar(
        select(Alert)
        .where(
            Alert.tenant_id == tenant_id,
            Alert.type == alert_type,
            Alert.status == ALERT_OPEN,
        )
        .order_by(Alert.created_at.desc())
        .limit(1)
    )


def _ensure_alert(
    session: Session,
    tenant_id: str,
    alert_type: str,
    message: str,
    *,
    available_nano: int | None = None,
    threshold_nano: int | None = None,
    meta: dict | None = None,
    now: datetime | None = None,
) -> Alert:
    now = now or utcnow()
    existing = _first_open_alert(session, tenant_id, alert_type)
    if existing is not None:
        existing.message = message
        existing.available_nano = available_nano
        existing.threshold_nano = threshold_nano
        if meta is not None:
            existing.meta = meta
        return existing
    alert = Alert(
        id=gen_id("alt"),
        tenant_id=tenant_id,
        type=alert_type,
        status=ALERT_OPEN,
        message=message,
        available_nano=available_nano,
        threshold_nano=threshold_nano,
        meta=meta or {},
        created_at=now,
    )
    session.add(alert)
    session.flush()
    return alert


def _resolve_type(session: Session, tenant_id: str, alert_type: str, now: datetime) -> None:
    alerts = session.scalars(
        select(Alert).where(
            Alert.tenant_id == tenant_id,
            Alert.type == alert_type,
            Alert.status == ALERT_OPEN,
        )
    ).all()
    for alert in alerts:
        alert.status = ALERT_RESOLVED
        alert.resolved_at = now


def resolve_alert(session: Session, alert_id: str, tenant_id: str | None = None) -> Alert:
    stmt = select(Alert).where(Alert.id == alert_id)
    if tenant_id is not None:
        stmt = stmt.where(Alert.tenant_id == tenant_id)
    alert = session.scalar(stmt)
    if alert is None:
        raise BillingError("alert_not_found", "alert not found", 404)
    if alert.status == ALERT_OPEN:
        alert.status = ALERT_RESOLVED
        alert.resolved_at = utcnow()
        session.flush()
    return alert


def record_insufficient_funds_alert(session: Session, wallet: Wallet, required_nano: int) -> Alert:
    """余额不足拦截时记录告警；同类型未解决告警去重，并保留最大所需金额。"""
    now = utcnow()
    available = wallet_available_nano(wallet)
    existing = _first_open_alert(session, wallet.tenant_id, ALERT_INSUFFICIENT_FUNDS)
    required = required_nano
    if existing is not None:
        required = max(int((existing.meta or {}).get("required_nano", 0)), required_nano)
    message = (
        f"Operation blocked: available {format_usd(available)} USD "
        f"is less than required {format_usd(required)} USD"
    )
    return _ensure_alert(
        session,
        wallet.tenant_id,
        ALERT_INSUFFICIENT_FUNDS,
        message,
        available_nano=available,
        meta={"required_nano": required, "required_usd": format_usd(required)},
        now=now,
    )


def refresh_balance_alerts(session: Session, wallet: Wallet, now: datetime | None = None) -> None:
    """在余额/冻结变动后同步预警状态：低余额、透支、余额不足拦截的自动恢复。"""
    now = now or utcnow()
    available = wallet_available_nano(wallet)

    threshold = wallet.low_balance_threshold_nano
    if threshold is not None and threshold > 0 and available <= threshold:
        _ensure_alert(
            session,
            wallet.tenant_id,
            ALERT_LOW_BALANCE,
            f"Available balance {format_usd(available)} USD is at or below threshold {format_usd(threshold)} USD",
            available_nano=available,
            threshold_nano=threshold,
            now=now,
        )
    else:
        _resolve_type(session, wallet.tenant_id, ALERT_LOW_BALANCE, now)

    if wallet.balance_nano < -wallet.credit_limit_nano:
        _ensure_alert(
            session,
            wallet.tenant_id,
            ALERT_OVERDRAFT,
            f"Wallet balance {format_usd(wallet.balance_nano)} USD exceeds credit limit "
            f"{format_usd(wallet.credit_limit_nano)} USD",
            available_nano=available,
            now=now,
        )
    else:
        _resolve_type(session, wallet.tenant_id, ALERT_OVERDRAFT, now)

    open_blocked = session.scalars(
        select(Alert).where(
            Alert.tenant_id == wallet.tenant_id,
            Alert.type == ALERT_INSUFFICIENT_FUNDS,
            Alert.status == ALERT_OPEN,
        )
    ).all()
    for alert in open_blocked:
        required = int((alert.meta or {}).get("required_nano", 0))
        if available >= required:
            alert.status = ALERT_RESOLVED
            alert.resolved_at = now


def record_ledger_entry(
    session: Session,
    wallet: Wallet,
    *,
    entry_type: str,
    amount_nano: int,
    description: str,
    reference_type: str | None = None,
    reference_id: str | None = None,
    idempotency_key: str | None = None,
    meta: dict | None = None,
    now: datetime | None = None,
) -> tuple[LedgerEntry, bool]:
    """钱包余额变动的唯一入口：更新余额、追加账本、刷新预警。

    返回 (ledger_entry, created)。若 idempotency_key 已存在则原样返回旧分录且不再扣款。
    """
    now = now or utcnow()
    if idempotency_key:
        existing = session.scalar(
            select(LedgerEntry).where(LedgerEntry.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return existing, False

    wallet.balance_nano += amount_nano
    wallet.updated_at = now
    entry = LedgerEntry(
        id=gen_id("led"),
        wallet_id=wallet.id,
        tenant_id=wallet.tenant_id,
        entry_type=entry_type,
        amount_nano=amount_nano,
        balance_after_nano=wallet.balance_nano,
        currency=wallet.currency,
        reference_type=reference_type,
        reference_id=reference_id,
        idempotency_key=idempotency_key,
        description=description,
        meta=meta or {},
        created_at=now,
    )
    session.add(entry)
    session.flush()
    refresh_balance_alerts(session, wallet, now)
    return entry, True
