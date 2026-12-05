"""Health rules: turn snapshots + webhook events into Healthy / Stale / Broken.

Pure functions with no I/O, so they're easy to test and to explain. The rules are
recorded in docs/DECISIONS.md (D-008):

Broken  - the connection is disabled, or a CONNECTION_BROKEN webhook arrived after our last
          check. The most recent evidence wins: a CONNECTION_FIXED webhook newer than a
          "disabled" snapshot means it's been repaired.
Stale   - not broken, but an open account's last successful holdings sync is older than
          STALE_AFTER_HOURS, or it still hasn't finished its initial sync / never synced
          INITIAL_SYNC_GRACE_HOURS after the connection was created.
Healthy - everything else.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from app.models import AccountSnapshot, ConnectionSnapshot, WebhookEvent


class Status(StrEnum):
    HEALTHY = "healthy"
    STALE = "stale"
    BROKEN = "broken"


INACTIVE_ACCOUNT_STATUSES = {"closed", "archived", "unavailable"}


@dataclass
class AccountHealth:
    account: AccountSnapshot
    fresh: bool
    note: str
    monitored: bool = True  # closed/archived accounts are shown but don't affect status


@dataclass
class ConnectionHealth:
    connection: ConnectionSnapshot
    status: Status
    summary: str
    next_step: str | None
    last_successful_sync: datetime | None
    accounts: list[AccountHealth] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    history: str | None = None  # 30-day outage summary, filled in by sync.build_dashboard
    daily: list[bool] = field(default_factory=list)  # 30 flags, oldest first: broken that day?


def _account_health(
    acct: AccountSnapshot, conn_created: datetime | None, now: datetime, stale_after: timedelta, grace: timedelta
) -> AccountHealth:
    if acct.status in INACTIVE_ACCOUNT_STATUSES:
        return AccountHealth(acct, True, f"Account is {acct.status}; not monitored.", monitored=False)
    past_grace = conn_created is None or now - conn_created > grace
    if acct.transactions_initial_sync_completed is False:
        if past_grace:
            return AccountHealth(acct, False, "Initial sync still hasn't finished.")
        return AccountHealth(acct, True, "Initial sync in progress.")
    if acct.holdings_last_sync is None:
        if past_grace:
            return AccountHealth(acct, False, "Holdings have never synced.")
        return AccountHealth(acct, True, "Waiting for the first sync.")
    if now - acct.holdings_last_sync > stale_after:
        return AccountHealth(acct, False, "Holdings haven't synced recently.")
    return AccountHealth(acct, True, "Up to date.")


def evaluate_connection(
    conn: ConnectionSnapshot,
    accounts: list[AccountSnapshot],
    latest_connection_event: WebhookEvent | None,
    now: datetime,
    stale_after_hours: int,
    initial_sync_grace_hours: int,
) -> ConnectionHealth:
    stale_after = timedelta(hours=stale_after_hours)
    grace = timedelta(hours=initial_sync_grace_hours)
    account_health = [_account_health(a, conn.created_date, now, stale_after, grace) for a in accounts]
    # The header shows the OLDEST sync among open accounts: "everything here is at least this fresh".
    # Showing the newest would let one fresh account hide a stale one. Never-synced counts as never.
    active = [a for a in accounts if a.status not in INACTIVE_ACCOUNT_STATUSES]
    syncs = [a.holdings_last_sync for a in active]
    last_sync = None if not syncs or any(t is None for t in syncs) else min(t for t in syncs if t is not None)

    notes: list[str] = []
    if conn.brokerage_maintenance:
        notes.append(f"{conn.brokerage_name} is in maintenance mode at SnapTrade; syncs may pause.")
    elif conn.brokerage_degraded:
        notes.append(f"SnapTrade reports degraded service for {conn.brokerage_name}.")

    event_is_newer = (
        latest_connection_event is not None and latest_connection_event.event_timestamp > conn.last_checked_at
    )
    newer_event_type = latest_connection_event.event_type if event_is_newer and latest_connection_event else None

    broken = (conn.disabled and newer_event_type != "CONNECTION_FIXED") or newer_event_type == "CONNECTION_BROKEN"
    if broken:
        # Account sync times look fine right up until the break, but nothing new will arrive.
        frozen = [
            h
            if h.account.status in INACTIVE_ACCOUNT_STATUSES
            else AccountHealth(h.account, False, "Frozen: no new data")
            for h in account_health
        ]
        return ConnectionHealth(
            connection=conn,
            status=Status.BROKEN,
            summary=(
                "This connection is broken. SnapTrade can't reach the brokerage, so any app using it "
                "is showing the last cached data."
            ),
            next_step=(
                f"Reconnect {conn.brokerage_name} in the SnapTrade Dashboard. This often happens after a "
                "password change or an expired brokerage session."
            ),
            last_successful_sync=last_sync,
            accounts=frozen,
            notes=notes,
        )
    stale_accounts = [h for h in account_health if not h.fresh]
    if stale_accounts:
        return ConnectionHealth(
            connection=conn,
            status=Status.STALE,
            summary=_stale_summary(len(stale_accounts), sum(h.monitored for h in account_health), stale_after_hours),
            next_step=(
                "SnapTrade syncs holdings daily. If this lasts more than a day, try reconnecting in the "
                "SnapTrade Dashboard; the brokerage may also be having problems."
            ),
            last_successful_sync=last_sync,
            accounts=account_health,
            notes=notes,
        )

    return ConnectionHealth(
        connection=conn,
        status=Status.HEALTHY,
        summary=_healthy_summary(account_health),
        next_step=None,
        last_successful_sync=last_sync,
        accounts=account_health,
        notes=notes,
    )


def _stale_summary(stale: int, monitored: int, hours: int) -> str:
    what = f"synced in over {hours} hours, or never finished syncing"
    if monitored == 1:
        return f"This account hasn't {what}."
    verb = "hasn't" if stale == 1 else "haven't"
    return f"{stale} of {monitored} accounts {verb} {what}."


def _healthy_summary(account_health: list[AccountHealth]) -> str:
    if not account_health:
        return "Connected. No accounts reported yet."
    if any(
        h.account.holdings_last_sync is None or h.account.transactions_initial_sync_completed is False
        for h in account_health
        if h.account.status not in INACTIVE_ACCOUNT_STATUSES
    ):
        return "Connected. The first sync is still in progress."
    return "Connected and syncing normally."


def relative_time(when: datetime | None, now: datetime) -> str:
    """'3 hours ago' style text for the dashboard."""
    if when is None:
        return "never"
    seconds = int((now - when).total_seconds())
    if seconds < 0:
        return "just now"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size:
            n = seconds // size
            return f"{n} {unit}{'s' if n != 1 else ''} ago"
    return "just now"
