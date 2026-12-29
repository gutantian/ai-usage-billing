from __future__ import annotations

import hmac

from fastapi import Depends, Header
from sqlalchemy.orm import Session

from .config import get_settings
from .database import get_db
from .errors import BillingError
from .models import Tenant
from .services.accounts import authenticate_tenant


def require_admin(
    authorization: str | None = Header(default=None),
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> str:
    token = x_admin_token
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token or not hmac.compare_digest(token, get_settings().admin_token):
        raise BillingError(
            "invalid_admin_token",
            "Missing or invalid admin token (use X-Admin-Token or Bearer)",
            401,
        )
    return "admin"


def require_tenant(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    db: Session = Depends(get_db),
) -> Tenant:
    raw_key: str | None = None
    if authorization and authorization.lower().startswith("bearer "):
        raw_key = authorization[7:].strip()
    elif x_api_key:
        raw_key = x_api_key.strip()
    return authenticate_tenant(db, raw_key)
