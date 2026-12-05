"""Pull the user's connections + accounts from SnapTrade and store them as snapshots,
and assemble the dashboard view from snapshots + webhook events."""

import threading
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AccountSnapshot, ConnectionSnapshot, User, WebhookEvent, utcnow
from app.services import alerts
from app.services.health import ConnectionHealth, Status, evaluate_connection
from app.services.snaptrade_api import Account, Connection, SnapTradeApi, snaptrade_api
from app.services.timeline import TimelineEntry, daily_history, describe, outage_summary
from app.services.tokens import call_with_token

CONNECTION_STATE_EVENTS = ("CONNECTION_BROKEN", "CONNECTION_FIXED")

# After a failed page-load sync, show the saved snapshot for a while instead of retrying on every
# load: when SnapTrade is down or slow, each retry can take up to ~40 s of timeouts. Process-local
# (one instance on Render's free tier); a restart just allows one early retry.
AUTO_REFRESH_BACKOFF = timedelta(minutes=2)
_failed_auto_refresh: dict[int, datetime] = {}
_failed_lock = threading.Lock()


AlertScheduler = Callable[[int, list[str]], None]

# One sync per user at a time. A page load and a webhook re-sync can overlap; both would insert the
# same new connection (unique constraint -> 500) or delete the same row twice. Process-local, like
# the token refresh lock: one instance on Render's free tier.
_sync_locks: dict[int, threading.Lock] = {}
_sync_locks_guard = threading.Lock()


def sync_lock(user_id: int) -> threading.Lock:
    """Also held by disconnect while it deletes, so a sync can't write rows for a deleted user."""
    with _sync_locks_guard:
        return _sync_locks.setdefault(user_id, threading.Lock())


def refresh_user_snapshots(
    db: Session, user_id: int, api: SnapTradeApi | None = None, schedule_alerts: AlertScheduler | None = None
) -> None:
    """Re-read connections and accounts from SnapTrade and replace this user's snapshots.

    `schedule_alerts(user_id, connection_ids)` receives connections that just broke. Request handlers
    pass one that runs after the response, so a slow SMTP server never delays a page. Without it
    (background callers, tests), alerts are sent inline.
    """
    api = api or snaptrade_api
    connections = call_with_token(db, user_id, api.list_connections)
    accounts = call_with_token(db, user_id, api.list_accounts)
    # Only the write is serialized: an overlapping sync never waits on SnapTrade's answers.
    with sync_lock(user_id):
        newly_disabled = _store(db, user_id, connections, accounts)

    if newly_disabled:
        if schedule_alerts is not None:
            schedule_alerts(user_id, newly_disabled)
        else:
            for connection_id in newly_disabled:
                alerts.maybe_alert_broken(db, user_id, connection_id)


def _store(db: Session, user_id: int, connections: list[Connection], accounts: list[Account]) -> list[str]:
    """Replace the user's snapshots with SnapTrade's answer; returns the connections that just broke."""
    now = utcnow()

    # An explicit SELECT, not db.get(): get() can answer from the session's identity map, which
    # wouldn't notice a disconnect committed by another request in the meantime. FOR UPDATE (Postgres)
    # holds off a disconnect or another sync on any instance until this write commits.
    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        # The user disconnected while we were talking to SnapTrade (e.g. a background re-sync
        # after a webhook). Don't recreate data for someone who asked us to delete it.
        db.rollback()
        return []

    # Two queries for all existing rows instead of one per connection/account.
    existing_conns = {
        r.connection_id: r for r in db.scalars(select(ConnectionSnapshot).where(ConnectionSnapshot.user_id == user_id))
    }
    existing_accts = {
        r.account_id: r for r in db.scalars(select(AccountSnapshot).where(AccountSnapshot.user_id == user_id))
    }

    newly_disabled: list[str] = []
    for c in connections:
        row = existing_conns.pop(c.id, None)
        if row is None:
            row = ConnectionSnapshot(user_id=user_id, connection_id=c.id)
            db.add(row)
        elif c.disabled and not row.disabled:
            # It was working last time we looked: catches breaks even if the webhook was missed.
            newly_disabled.append(c.id)
        row.brokerage_name = c.brokerage_name
        row.brokerage_logo_url = c.brokerage_logo_url
        row.brokerage_degraded = c.brokerage_degraded
        row.brokerage_maintenance = c.brokerage_maintenance
        row.disabled = c.disabled
        row.disabled_date = c.disabled_date
        row.created_date = c.created_date
        row.last_checked_at = now

    for a in accounts:
        arow = existing_accts.pop(a.id, None)
        if arow is None:
            arow = AccountSnapshot(user_id=user_id, account_id=a.id)
            db.add(arow)
        arow.connection_id = a.connection_id
        arow.kind = a.kind
        arow.name = a.name
        arow.masked_number = a.masked_number
        arow.status = a.status
        arow.holdings_last_sync = a.holdings_last_sync
        arow.transactions_last_sync = a.transactions_last_sync
        arow.transactions_initial_sync_completed = a.transactions_initial_sync_completed
        arow.last_checked_at = now

    # Whatever is left wasn't in SnapTrade's answer: the user deleted it, so drop it from the dashboard.
    for gone in (*existing_conns.values(), *existing_accts.values()):
        db.delete(gone)
    user.last_synced_at = now
    with _failed_lock:
        _failed_auto_refresh.pop(user_id, None)
    # Retention: the outage history needs 30 days; keep 90 and drop the rest.
    cutoff = now - timedelta(days=get_settings().event_retention_days)
    db.execute(delete(WebhookEvent).where(WebhookEvent.user_id == user_id, WebhookEvent.event_timestamp < cutoff))
    db.commit()
    return newly_disabled


def note_auto_refresh_failed(user_id: int) -> None:
    now = utcnow()
    with _failed_lock:
        for uid in [u for u, t in _failed_auto_refresh.items() if now - t >= AUTO_REFRESH_BACKOFF]:
            del _failed_auto_refresh[uid]
        _failed_auto_refresh[user_id] = now


def auto_refresh_backing_off(user_id: int) -> bool:
    """True for a short while after this user's page-load sync failed."""
    with _failed_lock:
        failed_at = _failed_auto_refresh.get(user_id)
    return failed_at is not None and utcnow() - failed_at < AUTO_REFRESH_BACKOFF


def reset_auto_refresh_backoff() -> None:
    with _failed_lock:
        _failed_auto_refresh.clear()


def needs_auto_refresh(user: User, max_age_minutes: int) -> bool:
    """Re-read SnapTrade on page load if we've never synced, or the snapshot is older than max_age."""
    if user.last_synced_at is None:
        return True
    return utcnow() - user.last_synced_at > timedelta(minutes=max_age_minutes)


def build_dashboard(db: Session, user_id: int) -> list[ConnectionHealth]:
    settings = get_settings()
    now = utcnow()
    conns = list(
        db.scalars(
            select(ConnectionSnapshot)
            .where(ConnectionSnapshot.user_id == user_id)
            .order_by(ConnectionSnapshot.brokerage_name)
        )
    )
    accounts = list(db.scalars(select(AccountSnapshot).where(AccountSnapshot.user_id == user_id)))
    state_events = list(
        db.scalars(
            select(WebhookEvent).where(
                WebhookEvent.user_id == user_id,
                WebhookEvent.event_type.in_(CONNECTION_STATE_EVENTS),
                WebhookEvent.event_timestamp >= now - timedelta(days=60),
            )
        )
    )
    result = []
    for conn in conns:
        mine = [e for e in state_events if e.connection_id == conn.connection_id]
        latest = max(mine, key=lambda e: e.event_timestamp, default=None)
        health = evaluate_connection(
            conn,
            [a for a in accounts if a.connection_id == conn.connection_id],
            latest,
            now,
            settings.stale_after_hours,
            settings.initial_sync_grace_hours,
        )
        broken = health.status is Status.BROKEN
        outages = outage_summary(mine, now, broken, disabled_since=conn.disabled_date)
        health.history = outages.text() if outages.incidents else None
        health.daily = daily_history(mine, now, broken, disabled_since=conn.disabled_date)
        result.append(health)
    # Problems first: broken, then stale, then healthy.
    order = {"broken": 0, "stale": 1, "healthy": 2}
    result.sort(key=lambda h: order[h.status.value])
    return result


def is_broken_now(db: Session, user_id: int, connection_id: str) -> bool:
    """The dashboard's own verdict for one connection. A CONNECTION_BROKEN webhook can arrive after
    newer evidence that the connection works (SnapTrade retries late), so it isn't proof by itself."""
    return any(
        h.connection.connection_id == connection_id and h.status is Status.BROKEN for h in build_dashboard(db, user_id)
    )


def recent_events(db: Session, user_id: int, limit: int = 50) -> list[TimelineEntry]:
    events = list(
        db.scalars(
            select(WebhookEvent)
            .where(WebhookEvent.user_id == user_id)
            .order_by(WebhookEvent.event_timestamp.desc())
            .limit(limit)
        )
    )
    return [describe(e) for e in events]
