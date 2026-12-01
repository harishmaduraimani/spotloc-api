from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
load_dotenv(ROOT_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(value: str | None, default: list[str]) -> list[str]:
    if not value:
        return list(default)
    return [item.strip() for item in value.split(",") if item.strip()]


def normalize_database_url(raw_url: str | None) -> str:
    """Normalize PostgreSQL URLs (including Render's postgres://) or fallback to SQLite."""
    if not raw_url or not raw_url.strip():
        legacy_db = os.getenv("SPOTLOC_DB_PATH")
        if legacy_db:
            return f"sqlite:///{Path(legacy_db).resolve()}"
        return f"sqlite:///{(ROOT_DIR / 'spotloc_v2.db').resolve()}"

    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://") and "+psycopg" not in url and "+psycopg2" not in url:
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


class Settings:
    """Central runtime configuration loaded from environment variables."""

    def __init__(self) -> None:
        self.env: str = os.getenv("SPOTLOC_ENV", "development").strip().lower()
        self.is_production: bool = self.env == "production"

        self.database_url: str = normalize_database_url(os.getenv("DATABASE_URL"))
        self.is_sqlite: bool = self.database_url.startswith("sqlite:")

        configured_secret = (os.getenv("SPOTLOC_SECRET_KEY") or "").strip()
        if not configured_secret:
            if self.is_production:
                raise RuntimeError(
                    "SPOTLOC_SECRET_KEY must be configured when SPOTLOC_ENV=production."
                )
            # Ephemeral development-only secret so local tests run cleanly without hardcoded keys
            configured_secret = secrets.token_urlsafe(48)
        self.secret_key: str = configured_secret
        self.secret_key_configured: bool = bool((os.getenv("SPOTLOC_SECRET_KEY") or "").strip())

        self.access_token_ttl_seconds: int = int(os.getenv("ACCESS_TOKEN_TTL_SECONDS", "900"))
        self.refresh_token_ttl_days: int = int(os.getenv("REFRESH_TOKEN_TTL_DAYS", "30"))
        self.free_reel_limit: int = int(os.getenv("FREE_REEL_LIMIT", "5"))

        self.cors_origins: list[str] = _parse_csv(
            os.getenv("SPOTLOC_CORS_ORIGINS"),
            [
                "http://localhost:8081",
                "http://localhost:19006",
                "https://localhost",
                "capacitor://localhost",
            ],
        )
        self.trust_proxy: bool = _parse_bool(os.getenv("SPOTLOC_TRUST_PROXY"), default=True)

        # Apify
        self.apify_token: str = (os.getenv("APIFY_TOKEN") or "").strip()
        self.apify_actor_id: str = os.getenv("APIFY_ACTOR_ID", "apify/instagram-scraper").strip()
        self.apify_timeout_seconds: int = int(os.getenv("APIFY_TIMEOUT_SECONDS", "120"))
        self.apify_max_retries: int = int(os.getenv("APIFY_MAX_RETRIES", "2"))
        self.apify_estimated_cost_per_run_usd: float = float(
            os.getenv("APIFY_ESTIMATED_COST_USD", "0.0025")
        )
        self.reel_cache_ttl_hours: int = int(os.getenv("REEL_CACHE_TTL_HOURS", "168"))
        self.reel_cache_version: str = os.getenv("REEL_CACHE_VERSION", "v2.0")

        # AI provider (Gemini Flash default)
        self.ai_provider: str = os.getenv("AI_PROVIDER", "gemini").strip().lower()
        self.gemini_api_key: str = (os.getenv("GEMINI_API_KEY") or "").strip()
        self.gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
        self.gemini_timeout_seconds: int = int(os.getenv("GEMINI_TIMEOUT_SECONDS", os.getenv("GEMINI_TIMEOUT", "90")))
        self.gemini_max_retries: int = int(os.getenv("GEMINI_MAX_RETRIES", "2"))
        self.gemini_input_cost_per_1m_usd: float = float(os.getenv("GEMINI_INPUT_COST_PER_1M_USD", "0.075"))
        self.gemini_output_cost_per_1m_usd: float = float(os.getenv("GEMINI_OUTPUT_COST_PER_1M_USD", "0.30"))
        self.prompt_version: str = os.getenv("SPOTLOC_PROMPT_VERSION", "2.0.0")

        # Geocoding
        self.geocoder_provider: str = os.getenv("GEOCODER_PROVIDER", "nominatim").strip().lower()
        self.nominatim_timeout_seconds: int = int(os.getenv("NOMINATIM_TIMEOUT_SECONDS", "30"))
        self.nominatim_min_interval_seconds: float = float(
            os.getenv("NOMINATIM_MIN_INTERVAL_SECONDS", "1.1")
        )

        # Worker
        self.embedded_worker: bool = _parse_bool(os.getenv("SPOTLOC_EMBEDDED_WORKER"), default=True)
        self.worker_poll_interval_seconds: float = float(
            os.getenv("WORKER_POLL_INTERVAL_SECONDS", "2.0")
        )
        self.worker_lease_seconds: int = int(os.getenv("WORKER_LEASE_SECONDS", "240"))
        self.worker_max_attempts: int = int(os.getenv("WORKER_MAX_ATTEMPTS", "3"))

        # Firebase / FCM
        self.firebase_service_account_json: str = (
            os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON") or ""
        ).strip()
        self.firebase_service_account_path: str = (
            os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH") or ""
        ).strip()

        # SMTP
        self.smtp_host: str = (os.getenv("SPOTLOC_SMTP_HOST") or "").strip()
        self.smtp_port: int = int(os.getenv("SPOTLOC_SMTP_PORT", "587"))
        self.smtp_user: str = (os.getenv("SPOTLOC_SMTP_USER") or "").strip()
        self.smtp_password: str = os.getenv("SPOTLOC_SMTP_PASSWORD") or ""
        self.smtp_from: str = (os.getenv("SPOTLOC_SMTP_FROM") or "").strip()
        self.smtp_use_ssl: bool = _parse_bool(os.getenv("SPOTLOC_SMTP_USE_SSL"), default=False)
        self.web_url: str = (os.getenv("SPOTLOC_WEB_URL") or "").strip()

        # Admin emails bootstrap
        self.admin_emails: set[str] = {
            e.lower() for e in _parse_csv(os.getenv("SPOTLOC_ADMIN_EMAILS"), [])
        }

    def safe_summary(self) -> dict[str, Any]:
        """Return non-sensitive diagnostic summary of runtime config."""
        return {
            "env": self.env,
            "database_dialect": "sqlite" if self.is_sqlite else "postgresql",
            "secret_key_configured": self.secret_key_configured,
            "ai_provider": self.ai_provider,
            "gemini_model": self.gemini_model,
            "gemini_configured": bool(self.gemini_api_key),
            "apify_configured": bool(self.apify_token),
            "fcm_configured": bool(
                self.firebase_service_account_json or self.firebase_service_account_path
            ),
            "smtp_configured": bool(self.smtp_host and self.smtp_from and self.web_url),
            "embedded_worker": self.embedded_worker,
            "prompt_version": self.prompt_version,
            "reel_cache_version": self.reel_cache_version,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reload_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()
