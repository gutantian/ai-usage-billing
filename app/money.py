from __future__ import annotations

from decimal import Decimal, InvalidOperation

NANO = 1_000_000_000


def usd_to_nano(value: object) -> int:
    """把 USD 金额（最多 9 位小数）精确转换为整数 nano-USD。"""
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:  # pragma: no cover - 防御性
        raise ValueError("invalid decimal amount") from exc
    if not dec.is_finite():
        raise ValueError("amount must be finite")
    scaled = dec * NANO
    if scaled != scaled.to_integral_value():
        raise ValueError("amount supports at most 9 decimal places")
    return int(scaled)


def nano_to_decimal(nano: int) -> Decimal:
    return (Decimal(nano) / Decimal(NANO)).quantize(Decimal("0.000000001"))


def format_usd(nano: int) -> str:
    """人类可读的 USD 字符串：至少 2 位小数，最多 9 位，去掉多余的 0。"""
    sign = "-" if nano < 0 else ""
    dec = Decimal(abs(nano)) / Decimal(NANO)
    text = format(dec, ".9f").rstrip("0")
    if text.endswith("."):
        text += "00"
    else:
        whole, frac = text.split(".")
        if len(frac) < 2:
            text = f"{whole}.{frac.ljust(2, '0')}"
    return f"{sign}{text}"


def ceil_div(numerator: int, denominator: int) -> int:
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator <= 0:
        return 0
    return (numerator + denominator - 1) // denominator
