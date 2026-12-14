"""Email alerts: configuration, opt-in, verified email, cooldown, triggers, content."""

from collections.abc import Iterator
from datetime import timedelta
from email.message import EmailMessage

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings, get_settings
from app.db import SessionLocal
from app.models import ConnectionSnapshot, User, utcnow
from app.services import alerts
from tests.conftest import API, Signer, sample_connection, sign_in
from tests.test_webhooks import payload, send

Outbox = list[tuple[EmailMessage, Settings]]


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[Outbox]:
    sent: Outbox = []
    monkeypatch.setattr(alerts, "sender", lambda msg, settings: sent.append((msg, settings)))
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "alert_from_email", "alerts@example.test")
    return sent


def make_user(opt_in: bool = True, verified: bool = True, email: str | None = "v@example.com") -> int:
    with SessionLocal() as db:
        user = User(snaptrade_sub="sub-1", email=email, email_verified=verified, alerts_opt_in=opt_in)
        db.add(user)
        db.flush()
        db.add(ConnectionSnapshot(user_id=user.id, connection_id="conn-1", brokerage_name="Maple Leaf Brokerage"))
        db.commit()
        return user.id


def alert(uid: int) -> bool:
    with SessionLocal() as db:
        return alerts.maybe_alert_broken(db, uid, "conn-1")


def test_alert_is_sent_and_contains_no_account_data(outbox: Outbox) -> None:
    uid = make_user()
    assert alert(uid) is True
    [(msg, _)] = outbox
    assert msg["To"] == "v@example.com" and "Maple Leaf Brokerage" in msg["Subject"]
    body = msg.get_content()
    assert "/settings" in body and "SnapTrade Dashboard" in body
    assert "****" not in body


def test_not_sent_when_smtp_not_configured(outbox: Outbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "smtp_host", "")
    assert alert(make_user()) is False and outbox == []


def test_not_sent_without_opt_in(outbox: Outbox) -> None:
    assert alert(make_user(opt_in=False)) is False and outbox == []


def test_not_sent_to_unverified_email(outbox: Outbox) -> None:
    assert alert(make_user(verified=False)) is False and outbox == []


def test_not_sent_without_email(outbox: Outbox) -> None:
    assert alert(make_user(email=None)) is False


def test_unknown_connection_is_ignored(outbox: Outbox) -> None:
    uid = make_user()
    with SessionLocal() as db:
        assert alerts.maybe_alert_broken(db, uid, "nope") is False


def test_cooldown_prevents_repeat_emails(outbox: Outbox) -> None:
    uid = make_user()
    assert alert(uid) is True
    assert alert(uid) is False
    with SessionLocal() as db:
        conn = db.scalars(select(ConnectionSnapshot)).one()
        conn.last_alert_sent_at = utcnow() - timedelta(hours=7)
        db.commit()
    assert alert(uid) is True
    assert len(outbox) == 2


def test_concurrent_alerts_send_one_email(outbox: Outbox, monkeypatch: pytest.MonkeyPatch) -> None:
    # A webhook alert and a dashboard sync can race. While the first is still talking to the SMTP
    # server, the second (another DB session, as in another request) must see the slot as taken.
    uid = make_user()
    inner: list[bool] = []
    started = False

    def slow_sender(msg: EmailMessage, settings: Settings) -> None:
        nonlocal started
        if not started:
            started = True
            inner.append(alert(uid))
        outbox.append((msg, settings))

    monkeypatch.setattr(alerts, "sender", slow_sender)
    assert alert(uid) is True
    assert inner == [False] and len(outbox) == 1


def test_smtp_failure_is_swallowed(outbox: Outbox, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(msg: EmailMessage, settings: Settings) -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(alerts, "sender", boom)
    uid = make_user()
    assert alert(uid) is False
    with SessionLocal() as db:
        assert db.scalars(select(ConnectionSnapshot)).one().last_alert_sent_at is None  # will retry next time


def test_broken_webhook_triggers_alert(client: TestClient, outbox: Outbox) -> None:
    make_user()
    send(client, payload(eventType="CONNECTION_BROKEN", connectionId="conn-1"))
    assert len(outbox) == 1


def test_late_broken_webhook_for_a_working_connection_does_not_alert(client: TestClient, outbox: Outbox) -> None:
    # SnapTrade retries webhooks 30+ minutes later. By then we may have seen the connection working
    # (newer snapshot): the dashboard says Healthy, so an email saying "broken" would be wrong.
    uid = make_user()
    with SessionLocal() as db:
        db.scalars(select(ConnectionSnapshot)).one().last_checked_at = utcnow()
        db.commit()
    late = (utcnow() - timedelta(minutes=40)).isoformat()
    resp = send(client, payload(eventType="CONNECTION_BROKEN", connectionId="conn-1", eventTimestamp=late))
    assert resp.json()["result"] == "stored"  # still on the timeline
    assert outbox == []
    with SessionLocal() as db:
        assert db.get(User, uid) is not None


def test_other_webhooks_do_not_alert(client: TestClient, outbox: Outbox) -> None:
    make_user()
    send(client, payload(eventType="CONNECTION_FIXED", connectionId="conn-1"))
    assert outbox == []


def test_sync_that_sees_a_newly_disabled_connection_alerts(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer, outbox: Outbox
) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection()])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)  # first sync: connection healthy
    with SessionLocal() as db:
        db.scalars(select(User)).one().alerts_opt_in = True
        db.commit()
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection(disabled=True)])
    page = client.get("/settings").text
    token = page.split('name="csrf_token" value="')[1].split('"')[0]
    client.post("/dashboard/refresh", data={"csrf_token": token})
    assert len(outbox) == 1


def test_connection_broken_at_first_sight_does_not_alert(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer, outbox: Outbox
) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection(disabled=True)])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)
    assert outbox == []


def _csrf(client: TestClient) -> str:
    return client.get("/settings").text.split('name="csrf_token" value="')[1].split('"')[0]


def test_settings_toggle(client: TestClient, snaptrade: respx.MockRouter, signer: Signer, outbox: Outbox) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)
    assert "Email me at" in client.get("/settings").text
    resp = client.post("/settings/alerts", data={"csrf_token": _csrf(client), "alerts_opt_in": "on"})
    assert resp.headers["location"] == "/settings?notice=saved"
    with SessionLocal() as db:
        assert db.scalars(select(User)).one().alerts_opt_in is True
    client.post("/settings/alerts", data={"csrf_token": _csrf(client)})  # unchecked box sends nothing
    with SessionLocal() as db:
        assert db.scalars(select(User)).one().alerts_opt_in is False


def test_settings_toggle_requires_csrf(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)
    assert client.post("/settings/alerts", data={"csrf_token": "x", "alerts_opt_in": "on"}).status_code == 403


def test_settings_explains_when_alerts_unavailable(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)
    assert "set up on this deployment" in client.get("/settings").text


def test_smtp_send_uses_starttls_and_login(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: int) -> None:
            calls.append(f"connect {host}:{port}")

        def __enter__(self) -> "FakeSMTP":
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def starttls(self, context: object) -> None:
            calls.append("starttls")

        def login(self, user: str, password: str) -> None:
            calls.append(f"login {user}")

        def send_message(self, msg: EmailMessage) -> None:
            calls.append("send")

    monkeypatch.setattr(alerts.smtplib, "SMTP", FakeSMTP)
    settings = Settings(smtp_host="smtp.example.test", smtp_username="me", smtp_password="pw", alert_from_email="a@b.c")
    alerts.smtp_send(alerts.build_message("v@example.com", "X", settings), settings)
    assert calls == ["connect smtp.example.test:587", "starttls", "login me", "send"]


def test_brokerage_name_with_newlines_cannot_inject_headers() -> None:
    settings = Settings(alert_from_email="a@b.c", smtp_host="h")
    msg = alerts.build_message("v@example.com", "Evil\r\nBcc: attacker@example.com", settings)
    assert msg["Bcc"] is None and "\n" not in msg["Subject"]


def test_request_path_syncs_schedule_alerts_instead_of_sending_inline(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer, outbox: Outbox
) -> None:
    from app.services import sync as sync_service

    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection()])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        db.scalars(select(User)).one().alerts_opt_in = True
        db.commit()
        uid = db.scalars(select(User.id)).one()
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection(disabled=True)])
    scheduled: list[tuple[int, list[str]]] = []
    with SessionLocal() as db:
        sync_service.refresh_user_snapshots(db, uid, schedule_alerts=lambda u, ids: scheduled.append((u, ids)))
    assert scheduled == [(uid, ["conn-1"])]
    assert outbox == []  # nothing sent during the sync itself
    alerts.send_broken_alerts(uid, ["conn-1"])
    assert len(outbox) == 1


def test_landing_page_mentions_email_only_when_alerts_are_set_up(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "smtp_host", "")
    assert "your inbox" not in client.get("/").text

    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    monkeypatch.setattr(settings, "alert_from_email", "alerts@example.test")
    assert "your inbox" in client.get("/").text
