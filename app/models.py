from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .constants import (
    EVENT_RECEIVED,
    PRICE_BOOK_DRAFT,
    RESERVATION_HELD,
    TENANT_ACTIVE,
    gen_id,
)
from .database import Base
from .timeutil import utcnow


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("ten"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=TENANT_ACTIVE)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    wallet: Mapped["Wallet"] = relationship(
        back_populates="tenant", uselist=False, cascade="all, delete-orphan"
    )
    api_keys: Mapped[list["ApiKey"]] = relationship(
        back_populates="tenant", cascade="all, delete-orphan"
    )


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("key"))
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False, default="default")
    key_prefix: Mapped[str] = mapped_column(String(24), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    tenant: Mapped[Tenant] = relationship(back_populates="api_keys")


class PriceBook(Base):
    __tablename__ = "price_books"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("pb"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=PRICE_BOOK_DRAFT, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    items: Mapped[list["PriceItem"]] = relationship(
        back_populates="price_book", cascade="all, delete-orphan", order_by="PriceItem.model"
    )


class PriceItem(Base):
    __tablename__ = "price_items"
    __table_args__ = (
        UniqueConstraint("price_book_id", "model", "meter", name="uq_price_item"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("pi"))
    price_book_id: Mapped[str] = mapped_column(
        ForeignKey("price_books.id", ondelete="CASCADE"), nullable=False, index=True
    )
    model: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    meter: Mapped[str] = mapped_column(String(32), nullable=False)
    # 计价单位：例如 1_000_000 tokens、3600 gpu-seconds、1 request
    unit_quantity: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 每个 unit_quantity 对应的价格，单位 nano-USD（1 USD = 1e9）
    unit_price_nano: Mapped[int] = mapped_column(BigInteger, nullable=False)

    price_book: Mapped[PriceBook] = relationship(back_populates="items")


class Wallet(Base):
    __tablename__ = "wallets"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("wal"))
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    # 余额（可为负，最多透支到 -credit_limit_nano）
    balance_nano: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # 预授权冻结金额（可用 = 余额 + 信用额度 - 冻结）
    frozen_nano: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    credit_limit_nano: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    low_balance_threshold_nano: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    tenant: Mapped[Tenant] = relationship(back_populates="wallet")


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        Index("ix_ledger_wallet_created", "wallet_id", "created_at"),
        Index("ix_ledger_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("led"))
    wallet_id: Mapped[str] = mapped_column(
        ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    entry_type: Mapped[str] = mapped_column(String(24), nullable=False)
    # 有符号：入账为正，扣费为负
    amount_nano: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_after_nano: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD")
    reference_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reference_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(160), nullable=True, unique=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class Reservation(Base):
    __tablename__ = "reservations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "request_key", name="uq_reservation_request_key"),
        Index("ix_reservation_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("res"))
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    wallet_id: Mapped[str] = mapped_column(
        ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    price_book_id: Mapped[str] = mapped_column(
        ForeignKey("price_books.id"), nullable=False, index=True
    )
    price_book_version: Mapped[int] = mapped_column(Integer, nullable=False)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    amount_nano: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    actual_amount_nano: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=RESERVATION_HELD, index=True)
    request_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    estimated_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    estimated_gpu_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    usage_event_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )


class UsageEvent(Base):
    __tablename__ = "usage_events"
    __table_args__ = (
        UniqueConstraint("tenant_id", "event_id", name="uq_usage_event_id"),
        Index("ix_usage_tenant_time", "tenant_id", "occurred_at"),
        Index("ix_usage_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("uev"))
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # 调用方提供的幂等事件 ID（例如 LiteLLM 的 litellm_call_id）
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="api")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=EVENT_RECEIVED)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gpu_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    price_book_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    price_book_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    amount_nano: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reservation_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    ledger_entry_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (Index("ix_alerts_tenant_status", "tenant_id", "status"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: gen_id("alt"))
    tenant_id: Mapped[str] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    message: Mapped[str] = mapped_column(String(300), nullable=False)
    available_nano: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    threshold_nano: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    meta: Mapped[dict[str, Any]] = mapped_column("metadata", JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
