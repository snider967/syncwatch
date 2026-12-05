"""Deleting user data: on Disconnect, and for accounts that can no longer be monitored.

DECISIONS D-019 (disconnect), D-035 (event retention), D-036 (abandoned accounts).
"""

from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import (
    AccountSnapshot,
    AuthAttempt,
    ConnectionSnapshot,
    OAuthToken,
    User,
    WebhookEvent,
    WebSession,
)

# A user with no tokens can't be monitored; keep their data this long after their last sign-in.
ABANDONED_AFTER = timedelta(days=30)
SWEEP_BATCH = 50  # bounded work per sign-in request


def delete_user_data(db: Session, user: User) -> None:
    """Remove everything SyncWatch stores about this user (caller commits). SQLite doesn't
    enforce FK cascades by default, so each table is cleared explicitly."""
    uid = user.id
    # Lock the user row first (Postgres), the same order a sync uses, so the two can't deadlock.
    db.execute(select(User.id).where(User.id == uid).with_for_update())
    session_hashes = list(db.scalars(select(WebSession.id_hash).where(WebSession.user_id == uid)))
    if session_hashes:
        db.execute(delete(AuthAttempt).where(AuthAttempt.web_session_hash.in_(session_hashes)))
    for model in (WebhookEvent, AccountSnapshot, ConnectionSnapshot, OAuthToken, WebSession):
        db.execute(delete(model).where(model.user_id == uid))
    db.delete(user)


def purge_abandoned_users(db: Session, now: datetime) -> int:
    """Delete users who have no tokens (expired/revoked) and haven't signed in for 30 days.

    Users with working tokens are kept: they're still monitored (webhooks, alerts) even if they
    never open the dashboard. Returns how many were deleted (caller commits).
    """
    has_tokens = select(OAuthToken.user_id)
    stale = list(
        db.scalars(
            select(User)
            .where(User.id.not_in(has_tokens), User.last_login_at < now - ABANDONED_AFTER)
            .limit(SWEEP_BATCH)
        )
    )
    for user in stale:
        delete_user_data(db, user)
    return len(stale)
