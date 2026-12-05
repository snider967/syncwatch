"""Pull the user's connections + accounts from SnapTrade and store them as snapshots,
and assemble the dashboard view from snapshots + webhook events."""

from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AccountSnapshot, ConnectionSnapshot, User, WebhookEvent, utcnow
from app.services import alerts
from app.services.health import ConnectionHealth, Status, evaluate_connection
from app.services.snaptrade_api import SnapTradeApi, snaptrade_api
from app.services.timeline import TimelineEntry, describe, outage_summary
from app.services.tokens import call_with_token

CONNECTION_STATE_EVENTS = ("CONNECTION_BROKEN", "CONNECTION_FIXED")


def refresh_user_snapshots(db: Session, user_id: int, api: SnapTradeApi | None = None) -> None:
    """Re-read connections and accounts from SnapTrade and replace this user's snapshots."""
    api = api or snaptrade_api
    connections = call_with_token(db, user_id, api.list_connections)
    accounts = call_with_token(db, user_id, api.list_accounts)
    now = utcnow()

    seen_connections = set()
    newly_disabled: list[str] = []
    for c in connections:
        seen_connections.add(c.id)
        row = db.scalars(
            select(ConnectionSnapshot).where(
                ConnectionSnapshot.user_id == user_id, ConnectionSnapshot.connection_id == c.id
            )
        ).first()
        is_new = row is None
        if row is None:
            row = ConnectionSnapshot(user_id=user_id, connection_id=c.id)
            db.add(row)
        row.brokerage_name = c.brokerage_name
        row.brokerage_logo_url = c.brokerage_logo_url
        row.brokerage_degraded = c.brokerage_degraded
        row.brokerage_maintenance = c.brokerage_maintenance
        if c.disabled and not is_new and not row.disabled:
            # It was working last time we looked: catches breaks even if the webhook was missed.
            newly_disabled.append(c.id)
        row.disabled = c.disabled
        row.disabled_date = c.disabled_date
        row.created_date = c.created_date
        row.last_checked_at = now

    seen_accounts = set()
    for a in accounts:
        seen_accounts.add(a.id)
        arow = db.scalars(
            select(AccountSnapshot).where(AccountSnapshot.user_id == user_id, AccountSnapshot.account_id == a.id)
        ).first()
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

    # Connections/accounts that disappeared (deleted by the user) are removed from the dashboard.
    db.execute(
        delete(ConnectionSnapshot).where(
            ConnectionSnapshot.user_id == user_id, ConnectionSnapshot.connection_id.not_in(seen_connections)
        )
    )
    db.execute(
        delete(AccountSnapshot).where(
            AccountSnapshot.user_id == user_id, AccountSnapshot.account_id.not_in(seen_accounts)
        )
    )
    user = db.get(User, user_id)
    if user is not None:
        user.last_synced_at = now
    db.commit()

    for connection_id in newly_disabled:
        alerts.maybe_alert_broken(db, user_id, connection_id)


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
        outages = outage_summary(mine, now, health.status is Status.BROKEN)
        health.history = outages.text() if outages.incidents else None
        result.append(health)
    # Problems first: broken, then stale, then healthy.
    order = {"broken": 0, "stale": 1, "healthy": 2}
    result.sort(key=lambda h: order[h.status.value])
    return result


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
