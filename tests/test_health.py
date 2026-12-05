"""Health rules (pure functions, no DB)."""

from datetime import UTC, datetime, timedelta

from app.models import AccountSnapshot, ConnectionSnapshot, WebhookEvent
from app.services.health import Status, evaluate_connection, relative_time
from app.services.snaptrade_api import parse_account, parse_connection

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
CHECKED = NOW - timedelta(minutes=5)


def conn(**kw: object) -> ConnectionSnapshot:
    defaults: dict[str, object] = {
        "connection_id": "c1",
        "brokerage_name": "Sandbox",
        "disabled": False,
        "disabled_date": None,
        "created_date": NOW - timedelta(days=30),
        "last_checked_at": CHECKED,
        "brokerage_degraded": False,
        "brokerage_maintenance": False,
    }
    defaults.update(kw)
    return ConnectionSnapshot(**defaults)


def acct(synced_hours_ago: float | None, initial: bool | None = True, status: str | None = "open") -> AccountSnapshot:
    return AccountSnapshot(
        account_id="a1",
        connection_id="c1",
        holdings_last_sync=NOW - timedelta(hours=synced_hours_ago) if synced_hours_ago is not None else None,
        transactions_initial_sync_completed=initial,
        status=status,
    )


def event(kind: str, minutes_ago: float) -> WebhookEvent:
    return WebhookEvent(event_type=kind, connection_id="c1", event_timestamp=NOW - timedelta(minutes=minutes_ago))


def evaluate(c: ConnectionSnapshot, accounts: list[AccountSnapshot], ev: WebhookEvent | None = None) -> Status:
    return evaluate_connection(c, accounts, ev, NOW, 48, 24).status


def test_recent_sync_is_healthy() -> None:
    assert evaluate(conn(), [acct(3)]) is Status.HEALTHY


def test_disabled_connection_is_broken() -> None:
    assert evaluate(conn(disabled=True, disabled_date=NOW - timedelta(days=1)), [acct(3)]) is Status.BROKEN


def test_broken_webhook_after_last_check_is_broken() -> None:
    assert evaluate(conn(), [acct(3)], event("CONNECTION_BROKEN", 1)) is Status.BROKEN


def test_old_broken_webhook_is_superseded_by_newer_snapshot() -> None:
    # The webhook said broken an hour ago, but our check 5 minutes ago saw it enabled.
    assert evaluate(conn(), [acct(3)], event("CONNECTION_BROKEN", 60)) is Status.HEALTHY


def test_fixed_webhook_after_disabled_snapshot_is_not_broken() -> None:
    assert evaluate(conn(disabled=True), [acct(3)], event("CONNECTION_FIXED", 1)) is Status.HEALTHY


def test_old_sync_is_stale() -> None:
    assert evaluate(conn(), [acct(49)]) is Status.STALE


def test_unfinished_initial_sync_past_grace_is_stale() -> None:
    assert evaluate(conn(), [acct(3, initial=False)]) is Status.STALE


def test_unfinished_initial_sync_within_grace_is_healthy() -> None:
    new_conn = conn(created_date=NOW - timedelta(hours=2))
    assert evaluate(new_conn, [acct(None, initial=False)]) is Status.HEALTHY


def test_never_synced_after_grace_is_stale() -> None:
    assert evaluate(conn(), [acct(None)]) is Status.STALE


def test_closed_accounts_are_ignored() -> None:
    assert evaluate(conn(), [acct(500, status="closed")]) is Status.HEALTHY


def test_no_accounts_is_healthy_with_message() -> None:
    h = evaluate_connection(conn(), [], None, NOW, 48, 24)
    assert h.status is Status.HEALTHY and "No accounts" in h.summary


def test_maintenance_adds_note() -> None:
    h = evaluate_connection(conn(brokerage_maintenance=True), [acct(3)], None, NOW, 48, 24)
    assert any("maintenance" in n for n in h.notes)


def test_relative_time() -> None:
    assert relative_time(None, NOW) == "never"
    assert relative_time(NOW - timedelta(seconds=30), NOW) == "just now"
    assert relative_time(NOW - timedelta(hours=1), NOW) == "1 hour ago"
    assert relative_time(NOW - timedelta(days=3), NOW) == "3 days ago"


def test_parse_account_uses_newest_holdings_time_and_masks_number() -> None:
    a = parse_account(
        {
            "id": "a1",
            "connection_id": "c1",
            "kind": "investment",
            "masked_account_number": "123456789",
            "sync_status": {
                "positions": "2026-12-04 10:00:00.000000+00:00",
                "balances": "2026-12-04T11:00:00Z",
                "orders": None,
                "transactions": {"initial_sync_completed": True, "last_successful_sync": "2026-12-03"},
            },
        }
    )
    assert a.holdings_last_sync == datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
    assert a.masked_number == "****6789"
    assert a.transactions_initial_sync_completed is True


def test_parse_connection_reads_disabled_and_brokerage() -> None:
    c = parse_connection(
        {
            "id": "c1",
            "disabled": True,
            "disabled_date": "2026-12-01T00:00:00Z",
            "brokerage": {"display_name": "Robinhood", "aws_s3_square_logo_url": "https://x/logo.png"},
        }
    )
    assert c.disabled and c.disabled_date is not None
    assert c.brokerage_name == "Robinhood" and c.brokerage_logo_url == "https://x/logo.png"


def test_accounts_under_a_broken_connection_are_marked_frozen() -> None:
    h = evaluate_connection(conn(disabled=True), [acct(3)], None, NOW, 48, 24)
    assert h.status is Status.BROKEN
    assert [a.fresh for a in h.accounts] == [False]
    assert "Frozen" in h.accounts[0].note


def test_first_sync_in_progress_has_its_own_summary() -> None:
    new_conn = conn(created_date=NOW - timedelta(hours=1))
    h = evaluate_connection(new_conn, [acct(None, initial=False)], None, NOW, 48, 24)
    assert h.status is Status.HEALTHY and "first sync" in h.summary


def test_header_shows_oldest_sync_among_open_accounts() -> None:
    fresh, stale = acct(2), acct(60)
    fresh.account_id, stale.account_id = "a1", "a2"
    closed = acct(900, status="closed")
    h = evaluate_connection(conn(), [fresh, stale, closed], None, NOW, 48, 24)
    assert h.last_successful_sync == NOW - timedelta(hours=60)


def test_header_says_never_if_any_open_account_never_synced() -> None:
    h = evaluate_connection(conn(created_date=NOW - timedelta(hours=1)), [acct(2), acct(None)], None, NOW, 48, 24)
    assert h.last_successful_sync is None


def test_stale_summary_grammar() -> None:
    one = evaluate_connection(conn(), [acct(60)], None, NOW, 48, 24)
    assert one.summary.startswith("This account hasn't synced")
    a1, a2 = acct(60), acct(3)
    a1.account_id, a2.account_id = "a1", "a2"
    two = evaluate_connection(conn(), [a1, a2], None, NOW, 48, 24)
    assert two.summary.startswith("1 of 2 accounts hasn't synced")


def test_closed_accounts_do_not_count_in_stale_summary() -> None:
    a1, closed = acct(60), acct(900, status="closed")
    a1.account_id, closed.account_id = "a1", "a2"
    h = evaluate_connection(conn(), [a1, closed], None, NOW, 48, 24)
    assert h.summary.startswith("This account hasn't synced")
