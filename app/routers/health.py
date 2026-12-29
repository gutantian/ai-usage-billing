from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..errors import BillingError

router = APIRouter(tags=["health"])


@router.get("/healthz")
def healthz() -> dict:
    settings = get_settings()
    return {"status": "ok", "service": settings.app_name, "version": settings.app_version}


@router.get("/readyz")
def readyz(db: Session = Depends(get_db)) -> dict:
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover - 依赖不可用路径
        raise BillingError("database_unavailable", f"Database check failed: {exc}", 503) from exc
    return {"status": "ready"}
