from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..constants import (
    EVENT_BILLED,
    LEDGER_USAGE,
    RESERVATION_HELD,
)
from ..models import LedgerEntry, Reservation, Tenant, UsageEvent, Wallet
from ..money import format_usd
from ..serializers import wallet_available_nano
from ..timeutil import utcnow


def reconcile(session: Session, tenant_id: str | None = None) -> dict:
    """账务对账（只读，不修改任何数据）。

    检查项：
    1. 钱包余额 == 该钱包全部账本分录金额之和；
    2. 钱包冻结金额 == 所有 held 预授权金额之和；
    3. 账本 usage 扣费合计/笔数 == 已计费（billed）用量事件金额合计/笔数；
    4. 已计费金额非负、冻结金额非负。
    另外把超出信用额度的透支余额列为 warning（业务上允许，但需要关注）。
    """
    stmt = select(Wallet)
    if tenant_id is not None:
        stmt = stmt.where(Wallet.tenant_id == tenant_id)
    wallets = list(session.scalars(stmt.order_by(Wallet.tenant_id)).all())

    issues: list[dict] = []
    warnings: list[dict] = []
    summaries: list[dict] = []

    for wallet in wallets:
        tenant = session.get(Tenant, wallet.tenant_id)
        slug = tenant.slug if tenant else None

        def add_issue(code: str, message: str, expected: int, actual: int) -> None:
            issues.append(
                {
                    "tenant_id": wallet.tenant_id,
                    "tenant_slug": slug,
                    "code": code,
                    "message": message,
                    "expected_nano": expected,
                    "expected_usd": format_usd(expected),
                    "actual_nano": actual,
                    "actual_usd": format_usd(actual),
                    "diff_nano": actual - expected,
                }
            )

        ledger_sum, ledger_count = session.execute(
            select(
                func.coalesce(func.sum(LedgerEntry.amount_nano), 0),
                func.count(LedgerEntry.id),
            ).where(LedgerEntry.wallet_id == wallet.id)
        ).one()
        ledger_sum = int(ledger_sum or 0)
        ledger_count = int(ledger_count or 0)
        if ledger_sum != wallet.balance_nano:
            add_issue(
                "balance_mismatch",
                "Wallet balance does not equal the sum of its ledger entries",
                ledger_sum,
                wallet.balance_nano,
            )

        held_sum, held_count = session.execute(
            select(
                func.coalesce(func.sum(Reservation.amount_nano), 0),
                func.count(Reservation.id),
            ).where(
                Reservation.tenant_id == wallet.tenant_id,
                Reservation.status == RESERVATION_HELD,
            )
        ).one()
        held_sum = int(held_sum or 0)
        held_count = int(held_count or 0)
        if held_sum != wallet.frozen_nano:
            add_issue(
                "frozen_mismatch",
                "Wallet frozen amount does not equal the sum of held reservations",
                held_sum,
                wallet.frozen_nano,
            )
        if wallet.frozen_nano < 0:
            add_issue("negative_frozen", "Wallet frozen amount is negative", 0, wallet.frozen_nano)

        usage_ledger_sum, usage_ledger_count = session.execute(
            select(
                func.coalesce(func.sum(LedgerEntry.amount_nano), 0),
                func.count(LedgerEntry.id),
            ).where(
                LedgerEntry.tenant_id == wallet.tenant_id,
                LedgerEntry.entry_type == LEDGER_USAGE,
            )
        ).one()
        usage_ledger_sum = int(usage_ledger_sum or 0)
        usage_ledger_count = int(usage_ledger_count or 0)

        billed_sum, billed_count = session.execute(
            select(
                func.coalesce(func.sum(UsageEvent.amount_nano), 0),
                func.count(UsageEvent.id),
            ).where(
                UsageEvent.tenant_id == wallet.tenant_id,
                UsageEvent.status == EVENT_BILLED,
            )
        ).one()
        billed_sum = int(billed_sum or 0)
        billed_count = int(billed_count or 0)
        if -usage_ledger_sum != billed_sum:
            add_issue(
                "usage_amount_mismatch",
                "Usage ledger charge total does not equal billed usage events total",
                -usage_ledger_sum,
                billed_sum,
            )
        if usage_ledger_count != billed_count:
            add_issue(
                "usage_count_mismatch",
                "Usage ledger entry count does not equal billed usage event count",
                usage_ledger_count,
                billed_count,
            )
        if billed_sum < 0:
            add_issue("negative_usage_total", "Billed usage total is negative", 0, billed_sum)

        if wallet.balance_nano < -wallet.credit_limit_nano:
            warnings.append(
                {
                    "tenant_id": wallet.tenant_id,
                    "tenant_slug": slug,
                    "code": "overdraft",
                    "message": "Wallet balance is below the negative credit limit",
                    "balance_nano": wallet.balance_nano,
                    "credit_limit_nano": wallet.credit_limit_nano,
                }
            )

        summaries.append(
            {
                "tenant_id": wallet.tenant_id,
                "tenant_slug": slug,
                "balance_nano": wallet.balance_nano,
                "ledger_sum_nano": ledger_sum,
                "ledger_entries": ledger_count,
                "frozen_nano": wallet.frozen_nano,
                "held_reservations_amount_nano": held_sum,
                "held_reservations": held_count,
                "billed_usage_nano": billed_sum,
                "billed_usage_events": billed_count,
                "available_nano": wallet_available_nano(wallet),
                "ok": not any(i["tenant_id"] == wallet.tenant_id for i in issues),
            }
        )

    return {
        "ok": len(issues) == 0,
        "checked_at": utcnow().isoformat() + "Z",
        "tenants_checked": len(summaries),
        "issues": issues,
        "warnings": warnings,
        "tenants": summaries,
    }
