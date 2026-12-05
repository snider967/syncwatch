"""Application settings, read from environment variables (or a local .env file).

Every secret comes from the environment so nothing sensitive is ever committed.
See .env.example for the full list.
"""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- SnapTrade OAuth app (Dashboard -> OAuth Apps) ---
    snaptrade_client_id: str = ""
    snaptrade_client_secret: str = ""
    # Commercial consumer key: only used to verify webhook signatures.
    snaptrade_consumer_key: str = ""
    snaptrade_issuer: str = "https://api.snaptrade.com"
    snaptrade_api_base: str = "https://api.snaptrade.com"
    snaptrade_dashboard_url: str = "https://dashboard.snaptrade.com"
    oauth_scopes: str = "openid email read webhook"

    # --- App ---
    base_url: str = "http://localhost:8000"
    database_url: str = "sqlite:///./syncwatch.db"
    # Fernet key (urlsafe base64, 32 bytes). Generate with:
    #   uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    token_encryption_key: str = ""
    session_secret: str = ""
    session_ttl_hours: int = 12

    # --- Health rules (see docs/DECISIONS.md, D-008) ---
    stale_after_hours: int = Field(default=48, ge=1)
    initial_sync_grace_hours: int = Field(default=24, ge=1)

    # --- Abuse limits ---
    refresh_cooldown_seconds: int = 60
    # Dashboard re-reads SnapTrade on load when the last sync is older than this.
    auto_refresh_minutes: int = Field(default=15, ge=1)
    # 4h: accepts SnapTrade's 3 retries (30 min, then exponential). Dedupe + timestamp-aware health
    # rules make late or replayed events harmless (DECISIONS D-011).
    # Webhook events older than this are deleted during each sync (privacy; Neon's free tier is 0.5 GB).
    event_retention_days: int = Field(default=90, ge=31)
    webhook_max_age_seconds: int = Field(default=4 * 3600, ge=60)

    # --- Email alerts (optional; off unless SMTP_HOST and ALERT_FROM_EMAIL are set) ---
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    alert_from_email: str = ""
    alert_cooldown_hours: int = Field(default=6, ge=1)

    @property
    def alerts_configured(self) -> bool:
        return bool(self.smtp_host and self.alert_from_email)

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url.rstrip('/')}/auth/callback"

    @property
    def is_https(self) -> bool:
        return self.base_url.startswith("https://")


@lru_cache
def get_settings() -> Settings:
    return Settings()
