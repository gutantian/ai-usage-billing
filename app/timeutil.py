from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    """返回不带 tzinfo 的 UTC 时间，保证 SQLite / PostgreSQL 行为一致。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat(timespec="milliseconds") + "Z"
