"""Plain-language timeline entries and the 30-day outage summary."""

import json
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal
from app.models import User, WebhookEvent
from app.services.timeline import describe, outage_summary
from app.services.webhooks import summarize_details

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


def ev(kind: str, hours_ago: float, details: dict | None = None) -> WebhookEvent:
    return WebhookEvent(
        event_type=kind,
        connection_id="c1",
        event_timestamp=NOW - timedelta(hours=hours_ago),
        details_json=json.dumps(details) if details else None,
    )


# --- describe -----------------------------------------------------------------


def test_broken_and_fixed_have_tones_and_explanations() -> None:
    broken, fixed = describe(ev("CONNECTION_BROKEN", 1)), describe(ev("CONNECTION_FIXED", 1))
    assert broken.tone == "bad" and "frozen" in (broken.detail or "")
    assert fixed.tone == "good" and fixed.title == "Connection fixed"


def test_failed_connection_attempt_is_explained() -> None:
    entry = describe(ev("CONNECTION_ATTEMPTED", 1, {"result": "INVALID_CREDENTIALS"}))
    assert entry.title == "Connection attempt failed" and entry.tone == "bad"
    assert "password" in (entry.detail or "")


def test_successful_connection_attempt() -> None:
    entry = describe(ev("CONNECTION_ATTEMPTED", 1, {"result": "SUCCESS"}))
    assert entry.title == "Connection attempt succeeded" and entry.tone == "good"


def test_partial_holdings_failure_names_the_parts() -> None:
    entry = describe(ev("ACCOUNT_HOLDINGS_UPDATED", 1, {"failed": ["positions", "total_value"]}))
    assert entry.tone == "bad" and "positions, total value" in (entry.detail or "")


def test_successful_holdings_sync_is_neutral() -> None:
    entry = describe(ev("ACCOUNT_HOLDINGS_UPDATED", 1))
    assert entry.title == "Holdings synced" and entry.tone == "neutral" and entry.detail is None


def test_unknown_event_type_still_gets_a_readable_title() -> None:
    assert describe(ev("SOMETHING_NEW", 1)).title == "Something new"


def test_corrupt_details_json_is_tolerated() -> None:
    e = ev("ACCOUNT_HOLDINGS_UPDATED", 1)
    e.details_json = "{not json"
    assert describe(e).title == "Holdings synced"


# --- summarize_details (what gets stored) ----------------------------------------


def test_attempt_result_is_stored_from_top_level_field() -> None:
    assert summarize_details("CONNECTION_ATTEMPTED", None, "INVALID_MFA_CODE") == {"result": "INVALID_MFA_CODE"}


def test_unknown_attempt_result_is_not_stored_verbatim() -> None:
    assert summarize_details("CONNECTION_ATTEMPTED", None, "<script>") == {"result": "OTHER"}


# --- outage_summary ---------------------------------------------------------------


def test_no_events_means_no_outages() -> None:
    s = outage_summary([], NOW, currently_broken=False)
    assert s.incidents == 0 and s.text().startswith("No outages")


def test_closed_outage_is_measured() -> None:
    s = outage_summary([ev("CONNECTION_BROKEN", 10), ev("CONNECTION_FIXED", 4)], NOW, currently_broken=False)
    assert s.incidents == 1 and s.broken_for == timedelta(hours=6)
    assert "1 outage" in s.text() and "6 hours" in s.text()


def test_ongoing_outage_counts_until_now() -> None:
    s = outage_summary([ev("CONNECTION_BROKEN", 27)], NOW, currently_broken=True)
    assert s.incidents == 1 and s.broken_for == timedelta(hours=27)


def test_open_outage_with_missed_fixed_webhook_has_unknown_length() -> None:
    s = outage_summary([ev("CONNECTION_BROKEN", 5)], NOW, currently_broken=False)
    assert s.incidents == 1 and s.broken_for == timedelta()


def test_outage_starting_before_window_is_clipped() -> None:
    events = [ev("CONNECTION_BROKEN", 24 * 31), ev("CONNECTION_FIXED", 24 * 29)]
    s = outage_summary(events, NOW, currently_broken=False)
    assert s.incidents == 1 and s.broken_for == timedelta(days=1)


def test_outages_entirely_outside_window_are_ignored() -> None:
    events = [ev("CONNECTION_BROKEN", 24 * 40), ev("CONNECTION_FIXED", 24 * 39)]
    assert outage_summary(events, NOW, currently_broken=False).incidents == 0


def test_repeated_broken_events_are_one_outage() -> None:
    events = [ev("CONNECTION_BROKEN", 10), ev("CONNECTION_BROKEN", 8), ev("CONNECTION_FIXED", 6)]
    s = outage_summary(events, NOW, currently_broken=False)
    assert s.incidents == 1 and s.broken_for == timedelta(hours=4)


def test_fixed_without_broken_counts_with_unknown_length() -> None:
    s = outage_summary([ev("CONNECTION_FIXED", 3)], NOW, currently_broken=False)
    assert s.incidents == 1 and s.broken_for == timedelta()


def test_short_outage_is_reported_in_minutes() -> None:
    s = outage_summary([ev("CONNECTION_BROKEN", 0.5), ev("CONNECTION_FIXED", 0.25)], NOW, currently_broken=False)
    assert "15 minutes" in s.text()


# --- end to end ---------------------------------------------------------------------


def test_dashboard_shows_outage_history_and_plain_timeline(client: TestClient) -> None:
    page = client.get("/demo").text
    assert "outage" in page.lower()
    assert "Connection attempt failed" in page and "two-factor code" in page
    assert "{&#34;" not in page and '{"failed"' not in page  # no raw JSON on the page


def test_stored_attempt_shows_up_in_users_timeline(client: TestClient) -> None:
    from app.services.sync import recent_events

    with SessionLocal() as db:
        db.add(User(snaptrade_sub="s"))
        db.commit()
        uid = db.scalars(select(User.id)).one()
        db.add(
            WebhookEvent(
                webhook_id="w1",
                user_id=uid,
                event_type="CONNECTION_ATTEMPTED",
                event_timestamp=NOW,
                details_json=json.dumps({"result": "NO_DATA"}),
            )
        )
        db.commit()
        [entry] = recent_events(db, uid)
    assert "no account data" in (entry.detail or "")


# --- daily_history ------------------------------------------------------------------

from app.services.timeline import daily_history, outage_intervals  # noqa: E402


def test_daily_history_has_30_days_and_marks_outage_days() -> None:
    flags = daily_history([ev("CONNECTION_BROKEN", 50), ev("CONNECTION_FIXED", 26)], NOW, currently_broken=False)
    assert len(flags) == 30
    # 50h ago → 26h ago touches the 2nd and 3rd most recent days, not today.
    assert flags[-1] is False and flags[-2] is True and flags[-3] is True and flags[-4] is False


def test_daily_history_marks_today_for_ongoing_outage() -> None:
    flags = daily_history([ev("CONNECTION_BROKEN", 2)], NOW, currently_broken=True)
    assert flags[-1] is True and sum(flags) == 1


def test_daily_history_all_clear() -> None:
    assert daily_history([], NOW, currently_broken=False) == [False] * 30


def test_outage_intervals_with_missed_fixed_is_a_point() -> None:
    [(start, end)] = outage_intervals([ev("CONNECTION_BROKEN", 5)], NOW, currently_broken=False)
    assert start == end


def test_demo_page_renders_history_strip(client: TestClient) -> None:
    page = client.get("/demo").text
    assert 'class="history-strip"' in page
    assert "with an outage" in page
