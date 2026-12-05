"""Fixture data for the public /demo page.

Reviewers can see every state (healthy, stale, broken, initial sync, maintenance) without
connecting a brokerage, and without using one of the Test app's 5 user slots. Nothing here
touches the database or SnapTrade. The objects are built fresh, relative to "now", so
"3 hours ago" always reads correctly. Brokerage names are fictional on purpose.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.config import get_settings
from app.models import AccountSnapshot, ConnectionSnapshot, WebhookEvent
from app.services.health import ConnectionHealth, Status, evaluate_connection
from app.services.timeline import TimelineEntry, daily_history, describe, outage_summary

STATUS_ORDER = {"broken": 0, "stale": 1, "healthy": 2}


@dataclass
class DemoData:
    connections: list[ConnectionHealth]
    events: list[TimelineEntry]
    names: dict[str, str]
    last_synced_at: datetime


def _conn(cid: str, name: str, now: datetime, **kw: object) -> ConnectionSnapshot:
    fields: dict[str, object] = {
        "connection_id": cid,
        "brokerage_name": name,
        "disabled": False,
        "disabled_date": None,
        "created_date": now - timedelta(days=90),
        "last_checked_at": now - timedelta(minutes=2),
        "brokerage_degraded": False,
        "brokerage_maintenance": False,
    }
    fields.update(kw)
    return ConnectionSnapshot(**fields)


def _acct(
    aid: str, cid: str, name: str, number: str, now: datetime, synced_hours: float | None, **kw: object
) -> AccountSnapshot:
    fields: dict[str, object] = {
        "account_id": aid,
        "connection_id": cid,
        "kind": "investment",
        "name": name,
        "masked_number": number,
        "status": "open",
        "holdings_last_sync": now - timedelta(hours=synced_hours) if synced_hours is not None else None,
        "transactions_last_sync": (now - timedelta(days=1)).date().isoformat(),
        "transactions_initial_sync_completed": True,
    }
    fields.update(kw)
    return AccountSnapshot(**fields)


def _event(n: int, kind: str, cid: str, now: datetime, hours_ago: float, details: str | None = None) -> WebhookEvent:
    return WebhookEvent(
        webhook_id=f"demo-{n}",
        event_type=kind,
        connection_id=cid,
        event_timestamp=now - timedelta(hours=hours_ago),
        details_json=details,
    )


def build_demo(now: datetime) -> DemoData:
    s = get_settings()
    conns = {
        "demo-maple": _conn("demo-maple", "Maple Leaf Brokerage", now),
        "demo-harbour": _conn("demo-harbour", "Harbour Investing", now),
        "demo-northstar": _conn(
            "demo-northstar", "Northstar Trading", now, disabled=True, disabled_date=now - timedelta(hours=27)
        ),
        "demo-fundy": _conn("demo-fundy", "Fundy Crypto Exchange", now, brokerage_maintenance=True),
        "demo-new": _conn("demo-new", "Saint John Securities", now, created_date=now - timedelta(hours=1)),
    }
    accounts = [
        _acct("a1", "demo-maple", "TFSA", "****4821", now, 3),
        _acct("a2", "demo-maple", "RRSP", "****9032", now, 3.5),
        _acct("a3", "demo-maple", "Old margin", "****1177", now, 900, status="closed"),
        _acct("a4", "demo-harbour", "Non-registered", "****6610", now, 71),
        _acct("a5", "demo-harbour", "FHSA", "****2045", now, 5),
        _acct("a6", "demo-northstar", "Margin", "****3388", now, 28),
        _acct("a7", "demo-fundy", "Spot wallet", "****7701", now, 20, kind="investment"),
        _acct("a8", "demo-new", "TFSA", "****5150", now, None, transactions_initial_sync_completed=False),
    ]
    events = [
        _event(1, "ACCOUNT_HOLDINGS_UPDATED", "demo-maple", now, 3),
        _event(2, "ACCOUNT_HOLDINGS_UPDATED", "demo-harbour", now, 5, '{"failed": ["positions"]}'),
        _event(3, "CONNECTION_ADDED", "demo-new", now, 1),
        _event(4, "CONNECTION_BROKEN", "demo-northstar", now, 27),
        _event(5, "CONNECTION_FIXED", "demo-maple", now, 75),
        _event(6, "CONNECTION_BROKEN", "demo-maple", now, 80),
        _event(7, "CONNECTION_ATTEMPTED", "demo-new", now, 1.2, '{"result": "INVALID_MFA_CODE"}'),
        _event(8, "CONNECTION_ATTEMPTED", "demo-new", now, 1.1, '{"result": "SUCCESS"}'),
    ]
    health = [
        evaluate_connection(
            c,
            [a for a in accounts if a.connection_id == cid],
            None,
            now,
            s.stale_after_hours,
            s.initial_sync_grace_hours,
        )
        for cid, c in conns.items()
    ]
    for h in health:
        mine = [e for e in events if e.connection_id == h.connection.connection_id]
        broken = h.status is Status.BROKEN
        since = h.connection.disabled_date
        outages = outage_summary(mine, now, broken, disabled_since=since)
        h.history = outages.text() if outages.incidents else None
        h.daily = daily_history(mine, now, broken, disabled_since=since)
    health.sort(key=lambda h: STATUS_ORDER[h.status.value])
    events.sort(key=lambda e: e.event_timestamp, reverse=True)
    return DemoData(
        connections=health,
        events=[describe(e) for e in events],
        names={cid: c.brokerage_name for cid, c in conns.items()},
        last_synced_at=now - timedelta(minutes=2),
    )
