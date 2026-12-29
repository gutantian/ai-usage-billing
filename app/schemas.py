from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .constants import ALLOWED_METERS
from .money import usd_to_nano


def _check_usd(value: Decimal, *, allow_negative: bool = False) -> Decimal:
    if not allow_negative and value < 0:
        raise ValueError("amount must be >= 0")
    try:
        usd_to_nano(value)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    return value


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------- Admin: tenants & API keys ----------


class TenantCreate(RequestModel):
    name: str = Field(min_length=1, max_length=120)
    slug: str | None = Field(default=None, min_length=2, max_length=64)
    create_key: bool = True
    key_name: str = Field(default="default", min_length=1, max_length=80)
    credit_limit_usd: Decimal = Field(default=Decimal("0"), ge=0)
    low_balance_threshold_usd: Decimal | None = Field(default=None, ge=0)

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}[a-z0-9]", v):
            raise ValueError("slug must be lowercase letters, digits and hyphens")
        return v

    @field_validator("credit_limit_usd", "low_balance_threshold_usd")
    @classmethod
    def _money(cls, v: Decimal | None) -> Decimal | None:
        if v is None:
            return v
        return _check_usd(v)


class TenantUpdate(RequestModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    status: Literal["active", "suspended"] | None = None
    credit_limit_usd: Decimal | None = Field(default=None, ge=0)
    low_balance_threshold_usd: Decimal | None = Field(default=None, ge=0)

    @field_validator("credit_limit_usd", "low_balance_threshold_usd")
    @classmethod
    def _money(cls, v: Decimal | None) -> Decimal | None:
        if v is None:
            return v
        return _check_usd(v)


class ApiKeyCreate(RequestModel):
    name: str = Field(default="default", min_length=1, max_length=80)


class RechargeRequest(RequestModel):
    amount_usd: Decimal = Field(gt=0)
    description: str = Field(default="manual recharge", min_length=1, max_length=255)

    @field_validator("amount_usd")
    @classmethod
    def _money(cls, v: Decimal) -> Decimal:
        return _check_usd(v)


class AdjustmentRequest(RequestModel):
    amount_usd: Decimal
    description: str = Field(min_length=1, max_length=255)

    @field_validator("amount_usd")
    @classmethod
    def _money(cls, v: Decimal) -> Decimal:
        _check_usd(v, allow_negative=True)
        if v == 0:
            raise ValueError("amount_usd must not be zero")
        return v


# ---------- Admin: price books ----------


class PriceItemIn(RequestModel):
    model: str = Field(min_length=1, max_length=120)
    meter: Literal["input_tokens", "output_tokens", "gpu_seconds"]
    unit_quantity: int = Field(gt=0, le=1_000_000_000_000)
    price_usd: Decimal = Field(ge=0)

    @field_validator("meter")
    @classmethod
    def _meter(cls, v: str) -> str:
        if v not in ALLOWED_METERS:
            raise ValueError(f"meter must be one of {ALLOWED_METERS}")
        return v

    @field_validator("price_usd")
    @classmethod
    def _money(cls, v: Decimal) -> Decimal:
        return _check_usd(v)


class PriceBookCreate(RequestModel):
    name: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=500)
    items: list[PriceItemIn] = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def _unique_items(self) -> "PriceBookCreate":
        seen: set[tuple[str, str]] = set()
        for item in self.items:
            key = (item.model, item.meter)
            if key in seen:
                raise ValueError(f"duplicate price item for model={item.model!r}, meter={item.meter!r}")
            seen.add(key)
        return self


# ---------- Tenant runtime: billing authorization ----------


class AuthorizeRequest(RequestModel):
    model: str = Field(min_length=1, max_length=120)
    input_tokens: int = Field(default=0, ge=0, le=2_000_000_000)
    max_output_tokens: int | None = Field(default=None, ge=0, le=2_000_000_000)
    gpu_seconds: int | None = Field(default=None, ge=0, le=2_000_000_000)
    ttl_seconds: int | None = Field(default=None, ge=1, le=86_400)


class CaptureRequest(RequestModel):
    input_tokens: int = Field(default=0, ge=0, le=2_000_000_000)
    output_tokens: int = Field(default=0, ge=0, le=2_000_000_000)
    gpu_seconds: int = Field(default=0, ge=0, le=2_000_000_000)
    event_id: str | None = Field(default=None, min_length=1, max_length=128)
    occurred_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _positive_usage(self) -> "CaptureRequest":
        if self.input_tokens + self.output_tokens + self.gpu_seconds <= 0:
            raise ValueError("at least one usage quantity must be > 0")
        return self


class UsageEventIn(RequestModel):
    event_id: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=120)
    input_tokens: int = Field(default=0, ge=0, le=2_000_000_000)
    output_tokens: int = Field(default=0, ge=0, le=2_000_000_000)
    gpu_seconds: int = Field(default=0, ge=0, le=2_000_000_000)
    reservation_id: str | None = Field(default=None, min_length=1, max_length=40)
    occurred_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _positive_usage(self) -> "UsageEventIn":
        if self.input_tokens + self.output_tokens + self.gpu_seconds <= 0:
            raise ValueError("at least one usage quantity must be > 0")
        return self


class UsageBatchIn(RequestModel):
    events: list[UsageEventIn] = Field(min_length=1, max_length=500)
