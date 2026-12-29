from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, get_settings


def _out(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def run_migrations() -> None:
    """执行 Alembic upgrade head（幂等）。"""
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", get_settings().database_url)
    # 避免 ConfigParser 对 URL 中 % 的插值问题
    cfg.set_main_option("sqlalchemy.url", cfg.get_main_option("sqlalchemy.url").replace("%", "%%"))
    command.upgrade(cfg, "head")


def _session():
    from .database import SessionLocal

    return SessionLocal()


# ---------------------------------------------------------------------------
# seed
# ---------------------------------------------------------------------------


def seed_demo() -> dict:
    from .money import format_usd
    from .schemas import AuthorizeRequest, CaptureRequest, TenantCreate, UsageBatchIn, UsageEventIn
    from .seed_data import ensure_default_price_book
    from .serializers import serialize_api_key
    from .services import accounts, billing

    session = _session()
    try:
        book = ensure_default_price_book(session)
        session.flush()
        tenant = accounts.get_tenant_by_slug(session, "demo")
        created = False
        api_key_obj = None
        raw_key = None

        if tenant is None:
            tenant, api_key_obj, raw_key = accounts.create_tenant(
                session,
                TenantCreate(name="Demo AI Tenant", slug="demo", key_name="demo-key"),
            )
            session.flush()
            accounts.recharge(
                session,
                tenant.id,
                int(Decimal("100") * 1_000_000_000),
                "seed initial credit",
                idempotency_key="seed-initial-credit",
            )
            # 1) 预授权 -> 捕获 完整链路（gpt-4o-mini）
            reservation, _, _ = billing.authorize(
                session,
                tenant,
                AuthorizeRequest(model="gpt-4o-mini", input_tokens=800, max_output_tokens=512),
                request_key="seed-reservation-1",
            )
            billing.capture_reservation(
                session,
                tenant,
                reservation.id,
                CaptureRequest(
                    input_tokens=812,
                    output_tokens=236,
                    event_id="seed-call-1",
                    metadata={"source": "seed"},
                ),
            )
            # 2) 直接用量事件（gpt-4o Token + 带 GPU 秒的模型）
            billing.ingest_usage_events(
                session,
                tenant,
                UsageBatchIn(
                    events=[
                        UsageEventIn(
                            event_id="seed-gpt4o-1",
                            model="gpt-4o",
                            input_tokens=1200,
                            output_tokens=450,
                            metadata={"source": "seed"},
                        ),
                        UsageEventIn(
                            event_id="seed-gpu-1",
                            model="llama-3.1-70b-gpu",
                            input_tokens=900,
                            output_tokens=260,
                            gpu_seconds=42,
                            metadata={"source": "seed"},
                        ),
                    ]
                ),
            )
            created = True
        session.commit()
        wallet = billing.get_wallet_summary(session, tenant)
        session.commit()
        result = {
            "created": created,
            "tenant_id": tenant.id,
            "tenant_slug": tenant.slug,
            "tenant_name": tenant.name,
            "raw_api_key": raw_key,
            "api_key": serialize_api_key(api_key_obj) if api_key_obj else None,
            "balance_usd": format_usd(wallet.balance_nano),
            "active_price_book": {"id": book.id, "version": book.version, "name": book.name},
            "note": (
                "Demo tenant created with sample usage."
                if created
                else "Demo tenant already exists; no new API key was issued. "
                "Run `python -m app.cli new-key --slug demo` to get a fresh key."
            ),
        }
        return result
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_init_db(_args) -> int:
    run_migrations()
    _out({"status": "ok", "message": "database migrated to head"})
    return 0


def cmd_seed(_args) -> int:
    run_migrations()
    _out(seed_demo())
    return 0


def cmd_create_tenant(args) -> int:
    run_migrations()
    from .money import usd_to_nano
    from .schemas import TenantCreate
    from .serializers import serialize_api_key, serialize_tenant, serialize_wallet
    from .services import accounts

    session = _session()
    try:
        payload = TenantCreate(
            name=args.name,
            slug=args.slug,
            key_name=args.key_name,
            credit_limit_usd=Decimal(args.credit_limit),
            low_balance_threshold_usd=(
                Decimal(args.low_threshold) if args.low_threshold is not None else None
            ),
        )
        tenant, api_key, raw_key = accounts.create_tenant(session, payload)
        session.flush()
        if args.recharge:
            accounts.recharge(
                session,
                tenant.id,
                usd_to_nano(args.recharge),
                "initial recharge by CLI",
                idempotency_key=f"cli-initial-{tenant.id}",
            )
        session.commit()
        wallet = accounts.get_tenant_or_404(session, tenant.id).wallet
        _out(
            {
                "tenant": serialize_tenant(tenant),
                "api_key": serialize_api_key(api_key) if api_key else None,
                "raw_api_key": raw_key,
                "wallet": serialize_wallet(wallet),
            }
        )
        return 0
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def cmd_new_key(args) -> int:
    run_migrations()
    from .serializers import serialize_api_key
    from .services import accounts

    session = _session()
    try:
        if args.tenant_id:
            tenant = accounts.get_tenant_or_404(session, args.tenant_id)
        elif args.slug:
            tenant = accounts.get_tenant_by_slug(session, args.slug)
            if tenant is None:
                raise SystemExit(f"tenant with slug={args.slug!r} not found")
        else:
            raise SystemExit("provide --slug or --tenant-id")
        key, raw_key = accounts.create_api_key(session, tenant, args.name)
        session.commit()
        _out(
            {
                "tenant_id": tenant.id,
                "tenant_slug": tenant.slug,
                "api_key": serialize_api_key(key),
                "raw_api_key": raw_key,
            }
        )
        return 0
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def cmd_reconcile(args) -> int:
    run_migrations()
    from .services import accounts
    from .services.reconciliation import reconcile

    session = _session()
    try:
        tenant_id = args.tenant_id
        if args.slug:
            tenant = accounts.get_tenant_by_slug(session, args.slug)
            if tenant is None:
                raise SystemExit(f"tenant with slug={args.slug!r} not found")
            tenant_id = tenant.id
        result = reconcile(session, tenant_id)
        session.rollback()
        _out(result)
        return 0 if result["ok"] else 1
    finally:
        session.close()


def cmd_expire(_args) -> int:
    run_migrations()
    from sqlalchemy import select

    from .models import Tenant
    from .services import billing

    session = _session()
    try:
        tenant_ids = list(session.scalars(select(Tenant.id)).all())
        expired = sum(billing.expire_stale_reservations(session, tid) for tid in tenant_ids)
        session.commit()
        _out({"expired_reservations": expired})
        return 0
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def cmd_serve(args) -> int:
    run_migrations()
    if args.seed:
        seed_result = seed_demo()
        print("Seed result:")
        _out(seed_result)
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="AI Usage Billing CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db", help="创建/升级数据库结构（Alembic upgrade head）")
    p.set_defaults(func=cmd_init_db)

    p = sub.add_parser("seed", help="初始化默认价目表与演示租户/示例用量（幂等）")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("create-tenant", help="创建租户、钱包与首个 API Key，可选初始充值")
    p.add_argument("--name", required=True)
    p.add_argument("--slug", default=None)
    p.add_argument("--key-name", default="default")
    p.add_argument("--recharge", default=None, help="初始充值金额 USD，例如 50")
    p.add_argument("--credit-limit", default="0", help="信用额度 USD，默认 0")
    p.add_argument("--low-threshold", default=None, help="低余额预警阈值 USD；默认取配置")
    p.set_defaults(func=cmd_create_tenant)

    p = sub.add_parser("new-key", help="为已有租户签发新的 API Key（仅显示一次）")
    p.add_argument("--slug", default=None)
    p.add_argument("--tenant-id", default=None)
    p.add_argument("--name", default="cli-key")
    p.set_defaults(func=cmd_new_key)

    p = sub.add_parser("reconcile", help="账务对账检查，异常时退出码为 1")
    p.add_argument("--tenant-id", default=None)
    p.add_argument("--slug", default=None)
    p.set_defaults(func=cmd_reconcile)

    p = sub.add_parser("expire-reservations", help="释放所有已过期的预授权冻结")
    p.set_defaults(func=cmd_expire)

    p = sub.add_parser("serve", help="执行迁移后启动 HTTP 服务")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--seed", action="store_true", help="启动前写入演示数据")
    p.add_argument("--reload", action="store_true", help="开发模式热重载（单进程）")
    p.set_defaults(func=cmd_serve)
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass
    parser = build_parser()
    args = parser.parse_args(argv)
    result = args.func(args)
    return int(result or 0)


if __name__ == "__main__":
    raise SystemExit(main())
