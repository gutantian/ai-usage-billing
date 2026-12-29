from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..constants import (
    ALLOWED_METERS,
    METER_GPU_SECONDS,
    METER_INPUT_TOKENS,
    METER_OUTPUT_TOKENS,
    PRICE_BOOK_ACTIVE,
    PRICE_BOOK_DRAFT,
    gen_id,
)
from ..errors import BillingError
from ..models import PriceBook, PriceItem
from ..money import ceil_div, format_usd, usd_to_nano
from ..timeutil import utcnow


@dataclass
class RatingLine:
    model: str
    meter: str
    quantity: int
    unit_quantity: int
    unit_price_nano: int
    amount_nano: int

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "meter": self.meter,
            "quantity": self.quantity,
            "unit_quantity": self.unit_quantity,
            "unit_price_nano": self.unit_price_nano,
            "price_usd": format_usd(self.unit_price_nano),
            "amount_nano": self.amount_nano,
            "amount_usd": format_usd(self.amount_nano),
        }


@dataclass
class RatingResult:
    model: str
    price_book_id: str
    price_book_version: int
    amount_nano: int
    lines: list[RatingLine] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "price_book_id": self.price_book_id,
            "price_book_version": self.price_book_version,
            "amount_nano": self.amount_nano,
            "lines": [line.to_dict() for line in self.lines],
        }


@dataclass
class HoldEstimate:
    rating: RatingResult
    input_tokens: int
    max_output_tokens: int
    gpu_seconds: int

    @property
    def amount_nano(self) -> int:
        return self.rating.amount_nano


def get_active_price_book(session: Session) -> PriceBook:
    book = session.scalar(
        select(PriceBook)
        .where(PriceBook.status == PRICE_BOOK_ACTIVE)
        .order_by(PriceBook.version.desc())
        .limit(1)
    )
    if book is None:
        raise BillingError(
            "no_active_price_book",
            "No active price book. Create one and activate it first.",
            503,
        )
    return book


def get_price_book(session: Session, price_book_id: str) -> PriceBook:
    book = session.get(PriceBook, price_book_id)
    if book is None:
        raise BillingError("price_book_not_found", "price book not found", 404)
    return book


def _items_by_meter(session: Session, price_book_id: str, model: str) -> dict[str, PriceItem]:
    items = session.scalars(
        select(PriceItem).where(
            PriceItem.price_book_id == price_book_id,
            PriceItem.model == model,
        )
    ).all()
    return {item.meter: item for item in items}


def rate_quantities(
    session: Session,
    book: PriceBook,
    model: str,
    quantities: dict[str, int],
) -> RatingResult:
    """按指定价目表版本计算费用。

    规则：
    - 对该模型非零用量的 meter，必须存在价格项，否则报错（避免静默漏计费）；
    - 每个 meter 的费用 = ceil(quantity * unit_price_nano / unit_quantity)；
    - 数量为 0 的 meter 不收费，即使该 meter 未定价。
    """
    by_meter = _items_by_meter(session, book.id, model)
    if not by_meter:
        raise BillingError(
            "model_not_priced",
            f"Model {model!r} is not priced in active price book v{book.version}",
            422,
            {"model": model, "price_book_version": book.version},
        )

    lines: list[RatingLine] = []
    for meter in ALLOWED_METERS:
        qty = quantities.get(meter, 0)
        if qty < 0:
            raise BillingError("invalid_quantity", f"quantity for {meter} must be >= 0", 422)
        if qty == 0:
            continue
        item = by_meter.get(meter)
        if item is None:
            raise BillingError(
                "meter_not_priced",
                f"Meter {meter!r} is not priced for model {model!r} in price book v{book.version}",
                422,
                {"model": model, "meter": meter, "price_book_version": book.version},
            )
        amount = ceil_div(qty * item.unit_price_nano, item.unit_quantity)
        lines.append(
            RatingLine(
                model=model,
                meter=meter,
                quantity=qty,
                unit_quantity=item.unit_quantity,
                unit_price_nano=item.unit_price_nano,
                amount_nano=amount,
            )
        )

    return RatingResult(
        model=model,
        price_book_id=book.id,
        price_book_version=book.version,
        amount_nano=sum(line.amount_nano for line in lines),
        lines=lines,
    )


def estimate_hold(
    session: Session,
    book: PriceBook,
    model: str,
    *,
    input_tokens: int = 0,
    max_output_tokens: int | None,
    gpu_seconds: int | None,
    settings: Settings,
) -> HoldEstimate:
    """预授权冻结估算：对模型已定价的 meter，按预估用量计算冻结金额。"""
    by_meter = _items_by_meter(session, book.id, model)
    if not by_meter:
        raise BillingError(
            "model_not_priced",
            f"Model {model!r} is not priced in active price book v{book.version}",
            422,
            {"model": model, "price_book_version": book.version},
        )

    estimates: dict[str, int] = {}
    if METER_INPUT_TOKENS in by_meter:
        estimates[METER_INPUT_TOKENS] = input_tokens
    if METER_OUTPUT_TOKENS in by_meter:
        estimates[METER_OUTPUT_TOKENS] = (
            max_output_tokens if max_output_tokens is not None else settings.default_max_output_tokens
        )
    if METER_GPU_SECONDS in by_meter:
        estimates[METER_GPU_SECONDS] = (
            gpu_seconds if gpu_seconds is not None else settings.default_gpu_estimate_seconds
        )

    rating = rate_quantities(session, book, model, estimates)
    return HoldEstimate(
        rating=rating,
        input_tokens=estimates.get(METER_INPUT_TOKENS, 0),
        max_output_tokens=estimates.get(METER_OUTPUT_TOKENS, 0),
        gpu_seconds=estimates.get(METER_GPU_SECONDS, 0),
    )


def create_price_book(session: Session, name: str, note: str, items: list) -> PriceBook:
    max_version = session.scalar(select(PriceBook.version).order_by(PriceBook.version.desc()).limit(1))
    version = (max_version or 0) + 1
    book = PriceBook(
        id=gen_id("pb"),
        version=version,
        name=name,
        note=note or "",
        status=PRICE_BOOK_DRAFT,
    )
    session.add(book)
    session.flush()
    for item in items:
        session.add(
            PriceItem(
                id=gen_id("pi"),
                price_book_id=book.id,
                model=item.model,
                meter=item.meter,
                unit_quantity=item.unit_quantity,
                unit_price_nano=usd_to_nano(item.price_usd),
            )
        )
    session.flush()
    session.refresh(book)
    return book


def activate_price_book(session: Session, price_book_id: str) -> PriceBook:
    book = get_price_book(session, price_book_id)
    if book.status == PRICE_BOOK_ACTIVE:
        return book
    if book.status != PRICE_BOOK_DRAFT:
        raise BillingError(
            "price_book_not_draft",
            f"Price book v{book.version} is {book.status} and cannot be activated again",
            409,
        )
    if not book.items:
        raise BillingError("empty_price_book", "Price book has no items", 422)
    others = session.scalars(
        select(PriceBook).where(PriceBook.status == PRICE_BOOK_ACTIVE, PriceBook.id != book.id)
    ).all()
    for other in others:
        other.status = "archived"
    book.status = PRICE_BOOK_ACTIVE
    book.activated_at = utcnow()
    session.flush()
    return book
