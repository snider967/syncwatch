"""Database tables.

All timestamps are stored in UTC. `UTCDateTime` makes sure we always get a
timezone-aware value back, even from SQLite (which drops the timezone).
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.expression import false

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Naive datetimes are not allowed; use UTC-aware values.")
        return value.astimezone(UTC)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            raise TypeError(f"Expected a datetime from the database, got {type(value).__name__}.")
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # The ID token's `sub`: SnapTrade's stable Personal user ID. Also `userId` in webhooks.
    snaptrade_sub: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(320))
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_login_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Last time the user pressed "Refresh status" (for the cooldown).
    last_manual_refresh_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Last successful read of connections/accounts from SnapTrade (None = never synced).
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Email me when a connection breaks (opt-in; only sent to a SnapTrade-verified address).
    alerts_opt_in: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class WebSession(Base):
    """Server-side browser session. The cookie holds only a random ID; we store its SHA-256."""

    __tablename__ = "web_sessions"

    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AuthAttempt(Base):
    """One in-flight "Sign in with SnapTrade" attempt: state + PKCE verifier + nonce."""

    __tablename__ = "auth_attempts"

    state: Mapped[str] = mapped_column(String(128), primary_key=True)
    web_session_hash: Mapped[str] = mapped_column(String(64), index=True)
    code_verifier: Mapped[str] = mapped_column(String(128))
    nonce: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    consumed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class OAuthToken(Base):
    """The current token pair for a user. Both tokens are Fernet-encrypted at rest."""

    __tablename__ = "oauth_tokens"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    access_token_encrypted: Mapped[str] = mapped_column(Text)
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    scope: Mapped[str] = mapped_column(String(255), default="")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


class ConnectionSnapshot(Base):
    """Latest known state of one brokerage connection, as read from GET /authorizations."""

    __tablename__ = "connections_snapshot"
    __table_args__ = (UniqueConstraint("user_id", "connection_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    connection_id: Mapped[str] = mapped_column(String(64))
    brokerage_name: Mapped[str] = mapped_column(String(255), default="Unknown brokerage")
    brokerage_logo_url: Mapped[str | None] = mapped_column(String(1024))
    brokerage_degraded: Mapped[bool] = mapped_column(Boolean, default=False)
    brokerage_maintenance: Mapped[bool] = mapped_column(Boolean, default=False)
    last_alert_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    disabled_date: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_date: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_checked_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AccountSnapshot(Base):
    """Latest known sync state of one account, as read from GET /accounts/all."""

    __tablename__ = "accounts_snapshot"
    __table_args__ = (UniqueConstraint("user_id", "account_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[str] = mapped_column(String(64))
    connection_id: Mapped[str] = mapped_column(String(64), index=True)
    kind: Mapped[str] = mapped_column(String(32), default="investment")
    name: Mapped[str | None] = mapped_column(String(255))
    masked_number: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str | None] = mapped_column(String(32))
    # Most recent of positions / balances / orders last-successful-sync times.
    holdings_last_sync: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Transactions sync is reported as a date ("all transactions up to this date").
    transactions_last_sync: Mapped[str | None] = mapped_column(String(10))
    transactions_initial_sync_completed: Mapped[bool | None] = mapped_column(Boolean)
    last_checked_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class WebhookEvent(Base):
    """One received webhook, used for idempotency and the event timeline."""

    __tablename__ = "webhook_events"
    # Timeline and outage queries filter by user and sort/limit by time.
    __table_args__ = (Index("ix_webhook_events_user_time", "user_id", "event_timestamp"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    webhook_id: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))  # see composite index
    event_type: Mapped[str] = mapped_column(String(64))
    connection_id: Mapped[str | None] = mapped_column(String(64), index=True)
    account_id: Mapped[str | None] = mapped_column(String(64))
    event_timestamp: Mapped[datetime] = mapped_column(UTCDateTime)
    # Only a small allow-listed summary of `details` (see services/webhooks.py).
    details_json: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
