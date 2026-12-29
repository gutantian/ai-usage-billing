from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .constants import PRICE_BOOK_ACTIVE
from .models import PriceBook
from .schemas import PriceItemIn
from .services.pricing import activate_price_book, create_price_book

# 参考定价（USD）：
# - gpt-4o-mini: $0.15 / 1M input tokens, $0.60 / 1M output tokens
# - gpt-4o:      $2.50 / 1M input tokens, $10.00 / 1M output tokens
# - text-embedding-3-small: $0.02 / 1M input tokens
# - llama-3.1-70b-gpu: 每 1M token 价格 + $0.50 / GPU 小时
# - gpu-a100-80g: 纯 GPU 时长 $2.00 / 小时
DEFAULT_PRICE_ITEMS: list[PriceItemIn] = [
    PriceItemIn(model="gpt-4o-mini", meter="input_tokens", unit_quantity=1_000_000, price_usd=Decimal("0.15")),
    PriceItemIn(model="gpt-4o-mini", meter="output_tokens", unit_quantity=1_000_000, price_usd=Decimal("0.60")),
    PriceItemIn(model="gpt-4o", meter="input_tokens", unit_quantity=1_000_000, price_usd=Decimal("2.50")),
    PriceItemIn(model="gpt-4o", meter="output_tokens", unit_quantity=1_000_000, price_usd=Decimal("10.00")),
    PriceItemIn(model="text-embedding-3-small", meter="input_tokens", unit_quantity=1_000_000, price_usd=Decimal("0.02")),
    PriceItemIn(model="llama-3.1-70b-gpu", meter="input_tokens", unit_quantity=1_000_000, price_usd=Decimal("0.20")),
    PriceItemIn(model="llama-3.1-70b-gpu", meter="output_tokens", unit_quantity=1_000_000, price_usd=Decimal("0.60")),
    PriceItemIn(model="llama-3.1-70b-gpu", meter="gpu_seconds", unit_quantity=3600, price_usd=Decimal("0.50")),
    PriceItemIn(model="gpu-a100-80g", meter="gpu_seconds", unit_quantity=3600, price_usd=Decimal("2.00")),
]


def ensure_default_price_book(session: Session) -> PriceBook:
    """若不存在 active 价目表，则创建默认 v1 并激活。"""
    active = session.scalar(
        select(PriceBook)
        .where(PriceBook.status == PRICE_BOOK_ACTIVE)
        .order_by(PriceBook.version.desc())
        .limit(1)
    )
    if active is not None:
        return active
    book = create_price_book(
        session,
        "Default AI price book",
        "Reference pricing: token + GPU-second",
        DEFAULT_PRICE_ITEMS,
    )
    return activate_price_book(session, book.id)
