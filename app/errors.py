from __future__ import annotations

from typing import Any


class BillingError(Exception):
    """业务错误，由 main.py 的异常处理器统一转换为 JSON。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


def not_found(resource: str) -> BillingError:
    return BillingError(f"{resource}_not_found", f"{resource} not found", 404)


def insufficient_funds(available_nano: int, required_nano: int) -> BillingError:
    from .money import format_usd

    return BillingError(
        "insufficient_funds",
        "Wallet available balance is not enough for this operation",
        402,
        {
            "available_nano": available_nano,
            "available_usd": format_usd(available_nano),
            "required_nano": required_nano,
            "required_usd": format_usd(required_nano),
        },
    )
