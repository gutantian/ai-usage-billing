from __future__ import annotations

from functools import lru_cache
from importlib import metadata
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _package_version() -> str:
    """从已安装包元数据取版本（pyproject 的 version），避免双处维护漂移。"""
    try:
        return metadata.version("ai-usage-billing")
    except metadata.PackageNotFoundError:  # 未安装场景（如源码直跑）
        return "0.0.0-dev"


def _default_sqlite_url() -> str:
    db_path = (PROJECT_ROOT / "data" / "billing.db").as_posix()
    return f"sqlite:///{db_path}"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_prefix="BILLING_",
        extra="ignore",
    )

    app_name: str = "AI Usage Billing Platform"
    app_version: str = Field(default_factory=_package_version)
    database_url: str = Field(default_factory=_default_sqlite_url)
    admin_token: str = "dev-admin-token-change-me"
    currency: str = "USD"
    default_max_output_tokens: int = 1024
    default_gpu_estimate_seconds: int = 60
    low_balance_default_usd: str = "5.00"
    reservation_ttl_seconds: int = 600
    max_page_size: int = 200


@lru_cache
def get_settings() -> Settings:
    return Settings()
