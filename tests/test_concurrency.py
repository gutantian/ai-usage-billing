from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import LedgerEntry, Tenant, UsageEvent
from app.schemas import UsageBatchIn, UsageEventIn
from app.services import billing
from app.services.reconciliation import reconcile


def test_concurrent_unique_usage_events_serialize_balance(client, make_tenant):
    t = make_tenant(name="Concurrency AI", recharge="10", threshold="0")
    tid = t["id"]
    n = 8
    unit_cost = 1000 * 150  # gpt-4o-mini input 1000 tokens = 150,000 nano
    barrier = Barrier(n)

    def worker(i: int):
        barrier.wait(timeout=15)
        session = SessionLocal()
        try:
            tenant = session.get(Tenant, tid)
            batch = UsageBatchIn(
                events=[
                    UsageEventIn(
                        event_id=f"conc-{i}",
                        model="gpt-4o-mini",
                        input_tokens=1000,
                    )
                ]
            )
            results = billing.ingest_usage_events(session, tenant, batch)
            session.commit()
            return results[0][0].status
        except Exception as exc:  # pragma: no cover - 失败时帮助定位
            session.rollback()
            return f"error:{type(exc).__name__}:{exc}"
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=n) as pool:
        statuses = list(pool.map(worker, range(n)))
    assert statuses == ["billed"] * n, statuses

    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - n * unit_cost
    assert bal["frozen_nano"] == 0

    session = SessionLocal()
    try:
        usage_count = session.scalar(
            select(func.count()).select_from(UsageEvent).where(UsageEvent.status == "billed")
        )
        ledger_usage_count = session.scalar(
            select(func.count()).select_from(LedgerEntry).where(LedgerEntry.entry_type == "usage")
        )
        assert usage_count == n
        assert ledger_usage_count == n
        rec = reconcile(session)
        assert rec["ok"] is True, rec
        session.rollback()
    finally:
        session.close()


def test_concurrent_duplicate_event_id_charges_once(client, make_tenant):
    t = make_tenant(name="Dup Concurrency AI", recharge="10", threshold="0")
    tid = t["id"]
    n = 8
    barrier = Barrier(n)
    payload = UsageBatchIn(
        events=[UsageEventIn(event_id="same-event", model="gpt-4o-mini", input_tokens=1000)]
    )

    def worker(_i: int) -> tuple[str, bool]:
        barrier.wait(timeout=15)
        session = SessionLocal()
        try:
            tenant = session.get(Tenant, tid)
            results = billing.ingest_usage_events(session, tenant, payload)
            event, duplicate = results[0]
            session.commit()
            return event.status, duplicate
        except Exception as exc:  # pragma: no cover
            session.rollback()
            return f"error:{type(exc).__name__}:{exc}", False
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(worker, range(n)))
    assert all(status == "billed" for status, _dup in results), results
    assert sum(1 for _status, dup in results if dup is False) == 1
    assert sum(1 for _status, dup in results if dup is True) == n - 1

    # 只扣一次费用
    bal = client.get("/v1/billing/balance", headers=t["auth"]).json()
    assert bal["balance_nano"] == 10_000_000_000 - 150_000
    session = SessionLocal()
    try:
        assert session.scalar(select(func.count()).select_from(UsageEvent)) == 1
        usage_ledger = session.scalars(
            select(LedgerEntry).where(LedgerEntry.entry_type == "usage")
        ).all()
        assert len(usage_ledger) == 1 and usage_ledger[0].amount_nano == -150_000
        assert reconcile(session)["ok"] is True
        session.rollback()
    finally:
        session.close()
