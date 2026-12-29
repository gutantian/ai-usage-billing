from __future__ import annotations

from uuid import uuid4

METER_INPUT_TOKENS = "input_tokens"
METER_OUTPUT_TOKENS = "output_tokens"
METER_GPU_SECONDS = "gpu_seconds"
ALLOWED_METERS = (METER_INPUT_TOKENS, METER_OUTPUT_TOKENS, METER_GPU_SECONDS)

TENANT_ACTIVE = "active"
TENANT_SUSPENDED = "suspended"

PRICE_BOOK_DRAFT = "draft"
PRICE_BOOK_ACTIVE = "active"
PRICE_BOOK_ARCHIVED = "archived"

RESERVATION_HELD = "held"
RESERVATION_CAPTURED = "captured"
RESERVATION_RELEASED = "released"
RESERVATION_EXPIRED = "expired"

EVENT_RECEIVED = "received"
EVENT_BILLED = "billed"
EVENT_REJECTED = "rejected"
EVENT_FAILED = "failed"

LEDGER_TOPUP = "topup"
LEDGER_USAGE = "usage"
LEDGER_ADJUSTMENT = "adjustment"
LEDGER_REFUND = "refund"

ALERT_LOW_BALANCE = "low_balance"
ALERT_INSUFFICIENT_FUNDS = "insufficient_funds"
ALERT_OVERDRAFT = "overdraft"
ALERT_OPEN = "open"
ALERT_RESOLVED = "resolved"


def gen_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:24]}"
