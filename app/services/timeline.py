"""Plain-language timeline entries and the 30-day outage summary.

Both are derived from stored webhook events, so they need no extra API calls or schedulers.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.models import WebhookEvent

# SnapTrade's documented `connectionAttemptedResult` values (docs/webhooks, CONNECTION_ATTEMPTED).
ATTEMPT_RESULTS = {
    "SUCCESS": "The connection attempt succeeded.",
    "AUTH_EXPIRED": "The brokerage sign-in took too long and expired. Try connecting again.",
    "INVALID_AUTH_CODE": "The brokerage rejected the sign-in code. Try connecting again.",
    "AUTH_NOT_IN_PROGRESS": "The brokerage sign-in was interrupted. Try connecting again.",
    "DIFFERENT_ACCOUNT": "A different brokerage login was used than the one already connected.",
    "UNCAUGHT_ERROR": "Something went wrong at SnapTrade or the brokerage. Try again later.",
    "INVALID_CREDENTIALS": "The brokerage username or password was wrong.",
    "INVALID_MFA_CODE": "The two-factor code was wrong or expired.",
    "NO_DATA": "The brokerage returned no account data for this login.",
}

TITLES = {
    "CONNECTION_ADDED": "Connection added",
    "CONNECTION_ATTEMPTED": "Connection attempt",
    "CONNECTION_BROKEN": "Connection broke",
    "CONNECTION_FIXED": "Connection fixed",
    "CONNECTION_UPDATED": "Connection updated",
    "CONNECTION_DELETED": "Connection deleted",
    "CONNECTION_FAILED": "Connection failed",
    "NEW_ACCOUNT_AVAILABLE": "New account found",
    "ACCOUNT_REMOVED": "Account removed",
    "ACCOUNT_HOLDINGS_UPDATED": "Holdings synced",
    "ACCOUNT_TRANSACTIONS_INITIAL_UPDATE": "Initial transaction history loaded",
    "ACCOUNT_TRANSACTIONS_UPDATED": "Transactions synced",
}

HOLDINGS_PARTS = {"positions": "positions", "balances": "balances", "orders": "orders", "total_value": "total value"}


@dataclass
class TimelineEntry:
    event: WebhookEvent
    title: str
    detail: str | None
    tone: str  # "bad", "good" or "neutral", used for styling


def describe(event: WebhookEvent) -> TimelineEntry:
    details: dict[str, object] = {}
    if event.details_json:
        try:
            parsed = json.loads(event.details_json)
            details = parsed if isinstance(parsed, dict) else {}
        except ValueError:
            details = {}

    title = TITLES.get(event.event_type, event.event_type.replace("_", " ").capitalize())
    detail: str | None = None
    tone = "neutral"

    if event.event_type == "CONNECTION_BROKEN":
        tone = "bad"
        detail = "SnapTrade lost access to the brokerage. Data is frozen until it's reconnected."
    elif event.event_type == "CONNECTION_FIXED":
        tone = "good"
        detail = "Access restored. Data will sync again."
    elif event.event_type == "CONNECTION_FAILED":
        tone = "bad"
    elif event.event_type == "CONNECTION_ATTEMPTED":
        result = str(details.get("result") or "")
        if result == "SUCCESS":
            tone = "good"
            title = "Connection attempt succeeded"
        elif result:
            tone = "bad"
            title = "Connection attempt failed"
        detail = ATTEMPT_RESULTS.get(result)
    elif event.event_type == "ACCOUNT_HOLDINGS_UPDATED":
        failed = details.get("failed")
        if isinstance(failed, list) and failed:
            tone = "bad"
            title = "Holdings sync partly failed"
            parts = ", ".join(HOLDINGS_PARTS.get(str(p), str(p)) for p in failed)
            detail = f"Couldn't update: {parts}. The brokerage may be having problems."
    return TimelineEntry(event=event, title=title, detail=detail, tone=tone)


@dataclass
class OutageSummary:
    incidents: int
    broken_for: timedelta

    def text(self) -> str:
        if self.incidents == 0:
            return "No outages recorded in the last 30 days."
        hours = self.broken_for.total_seconds() / 3600
        amount = f"{hours:.0f} hours" if hours >= 1.5 else f"{max(1, round(hours * 60))} minutes"
        plural = "s" if self.incidents != 1 else ""
        return f"{self.incidents} outage{plural} in the last 30 days, broken for about {amount} in total."


def outage_intervals(
    events: list[WebhookEvent], now: datetime, currently_broken: bool, disabled_since: datetime | None = None
) -> list[tuple[datetime, datetime]]:
    """Broken periods as (start, end) pairs, oldest first. The single source of truth for outages.

    * BROKEN ... FIXED            -> (broken, fixed)
    * BROKEN, still broken now    -> (broken, now)
    * BROKEN, but FIXED was missed -> a point (broken, broken): an incident of unknown length
    * FIXED with no BROKEN seen    -> a point (fixed, fixed): it broke before our records began
    * broken now, no open BROKEN   -> (disabled_since, now): the sync saw the break, no webhook did
      (missed, or no webhook scope). `disabled_since` is the snapshot's disabled_date; if it's
      missing, in the future, or older than the last recorded outage, we count from now.
    """
    relevant = sorted(
        (e for e in events if e.event_type in ("CONNECTION_BROKEN", "CONNECTION_FIXED")),
        key=lambda e: e.event_timestamp,
    )
    intervals: list[tuple[datetime, datetime]] = []
    broken_since: datetime | None = None
    for e in relevant:
        if e.event_type == "CONNECTION_BROKEN":
            if broken_since is None:
                broken_since = e.event_timestamp
        elif broken_since is not None:
            intervals.append((broken_since, e.event_timestamp))
            broken_since = None
        else:
            intervals.append((e.event_timestamp, e.event_timestamp))
    if broken_since is not None:
        intervals.append((broken_since, now if currently_broken else broken_since))
    elif currently_broken:
        last_end = intervals[-1][1] if intervals else None
        usable = (
            disabled_since is not None and disabled_since <= now and (last_end is None or disabled_since > last_end)
        )
        intervals.append((disabled_since if usable and disabled_since else now, now))
    return intervals


def outage_summary(
    events: list[WebhookEvent],
    now: datetime,
    currently_broken: bool,
    window: timedelta = timedelta(days=30),
    disabled_since: datetime | None = None,
) -> OutageSummary:
    """Count outages that overlap the window and sum the broken time inside it."""
    start = now - window
    incidents = 0
    total = timedelta()
    for begin, end in outage_intervals(events, now, currently_broken, disabled_since):
        if end >= start:
            incidents += 1
            total += max(end - max(begin, start), timedelta())
    return OutageSummary(incidents=incidents, broken_for=total)


def daily_history(
    events: list[WebhookEvent],
    now: datetime,
    currently_broken: bool,
    days: int = 30,
    disabled_since: datetime | None = None,
) -> list[bool]:
    """One flag per day (oldest first, today last): True if the connection was broken at any point."""
    intervals = outage_intervals(events, now, currently_broken, disabled_since)
    today_end = now
    flags = []
    for i in range(days - 1, -1, -1):
        day_end = today_end - timedelta(days=i)
        day_start = day_end - timedelta(days=1)
        flags.append(any(start <= day_end and end >= day_start for start, end in intervals))
    return flags
