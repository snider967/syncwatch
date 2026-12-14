"""Dashboard, refresh, disconnect, headers and health check, end to end with mocks."""

from datetime import timedelta

import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import (
    AccountSnapshot,
    ConnectionSnapshot,
    OAuthToken,
    User,
    WebhookEvent,
    WebSession,
    utcnow,
)
from tests.conftest import API, REVOKE_URL, Signer, sample_account, sample_connection, sign_in


def recent(hours: float) -> str:
    return (utcnow() - timedelta(hours=hours)).isoformat()


def csrf(client: TestClient) -> str:
    page = client.get("/settings").text
    return page.split('name="csrf_token" value="')[1].split('"')[0]


def mock_data(router: respx.MockRouter, connections: list[dict], accounts: list[dict]) -> None:
    router.get(f"{API}/authorizations").respond(json=connections)
    router.get(f"{API}/accounts/all").respond(json={"results": accounts})


def test_landing_page_offers_sign_in(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200 and "Sign in with SnapTrade" in resp.text


def test_dashboard_requires_sign_in(client: TestClient) -> None:
    assert client.get("/dashboard").headers["location"] == "/"


def test_dashboard_shows_each_status(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(
        snaptrade,
        [
            sample_connection(id="c-ok", brokerage={"display_name": "Healthy Broker"}),
            sample_connection(id="c-stale", brokerage={"display_name": "Stale Broker"}),
            sample_connection(id="c-bad", brokerage={"display_name": "Broken Broker"}, disabled=True),
        ],
        [
            sample_account(recent(2), id="a1", connection_id="c-ok"),
            sample_account(recent(72), id="a2", connection_id="c-stale"),
            sample_account(recent(2), id="a3", connection_id="c-bad"),
        ],
    )
    sign_in(client, snaptrade, signer)
    page = client.get("/dashboard").text
    # Broken first, then stale, then healthy.
    assert page.index("Broken Broker") < page.index("Stale Broker") < page.index("Healthy Broker")
    assert "badge broken" in page and "badge stale" in page and "badge healthy" in page
    assert "Reconnect Broken Broker" in page
    assert "****8443" in page


def test_empty_state(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    assert "No connections yet" in client.get("/dashboard").text


def test_api_401_triggers_one_refresh(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    # Now the API starts rejecting the old token; refresh hands out a new one.
    snaptrade.get(f"{API}/authorizations").mock(
        side_effect=lambda req: respx.MockResponse(
            status_code=401 if req.headers["authorization"] == "Bearer access-1" else 200, json=[]
        )
    )
    from tests.conftest import TOKEN_URL

    snaptrade.post(TOKEN_URL).respond(
        json={"access_token": "access-2", "refresh_token": "refresh-2", "expires_in": 600}
    )
    resp = client.post("/dashboard/refresh", data={"csrf_token": csrf(client)})
    assert resp.headers["location"] == "/dashboard?notice=refreshed"


def test_refresh_requires_csrf(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    assert client.post("/dashboard/refresh", data={"csrf_token": "nope"}).status_code == 403


def test_refresh_has_cooldown(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    token = csrf(client)
    assert client.post("/dashboard/refresh", data={"csrf_token": token}).headers["location"].endswith("refreshed")
    assert client.post("/dashboard/refresh", data={"csrf_token": token}).headers["location"].endswith("cooldown")


def test_expired_authorization_signs_user_out(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        row = db.scalars(select(OAuthToken)).one()
        row.expires_at = utcnow() - timedelta(minutes=5)
        db.commit()
    from tests.conftest import TOKEN_URL

    snaptrade.post(TOKEN_URL).respond(json={"error": "invalid_grant"}, status_code=400)
    resp = client.post("/dashboard/refresh", data={"csrf_token": csrf(client)})
    assert resp.status_code == 401 and "sign in again" in resp.text.lower()


def test_disconnect_revokes_then_deletes_everything(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [sample_connection()], [sample_account(recent(2))])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()
        db.add(WebhookEvent(webhook_id="w", user_id=uid, event_type="CONNECTION_FIXED", event_timestamp=utcnow()))
        db.commit()
    revoke = snaptrade.post(REVOKE_URL).respond(status_code=200)

    resp = client.post("/settings/disconnect", data={"csrf_token": csrf(client), "confirm": "yes"})
    assert resp.status_code == 200 and "confirmed" in resp.text
    body = revoke.calls.last.request.content
    assert b"token=refresh-1" in body and b"token_type_hint=refresh_token" in body
    with SessionLocal() as db:
        for model in (User, OAuthToken, ConnectionSnapshot, AccountSnapshot, WebhookEvent, WebSession):
            assert db.scalar(select(func.count()).select_from(model)) == 0, model.__name__


def test_failed_revocation_keeps_data_and_says_so(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [sample_connection()], [sample_account(recent(2))])
    sign_in(client, snaptrade, signer)
    snaptrade.post(REVOKE_URL).respond(status_code=503)
    resp = client.post("/settings/disconnect", data={"csrf_token": csrf(client), "confirm": "yes"})
    assert resp.status_code == 502 and "still active" in resp.text
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(User)) == 1
        assert db.scalar(select(func.count()).select_from(OAuthToken)) == 1


def test_disconnect_requires_csrf(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    assert client.post("/settings/disconnect", data={"csrf_token": "x"}).status_code == 403


def test_security_headers(client: TestClient) -> None:
    resp = client.get("/")
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"


def test_session_cookie_is_httponly_and_lax(client: TestClient, snaptrade: respx.MockRouter) -> None:
    resp = client.get("/auth/login")
    cookie = resp.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_healthz(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok", "version": "dev"}
    assert client.get("/healthz/db").json() == {"status": "ok", "version": "dev"}


def test_unknown_page_is_friendly_404(client: TestClient) -> None:
    resp = client.get("/nope")
    assert resp.status_code == 404 and "Page not found" in resp.text


def test_rate_limit_key_ignores_forged_forwarded_for() -> None:
    from starlette.requests import Request

    from app.security import client_ip

    scope = {"type": "http", "headers": [(b"x-forwarded-for", b"1.2.3.4, 203.0.113.9")], "client": ("10.0.0.1", 1)}
    assert client_ip(Request(scope)) == "203.0.113.9"


def test_zero_connections_do_not_hit_the_api_on_every_load(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)  # sign-in performs the first sync
    calls_before = snaptrade.calls.call_count
    client.get("/dashboard")
    client.get("/dashboard")
    assert snaptrade.calls.call_count == calls_before


def test_dashboard_re_reads_snaptrade_when_snapshot_is_old(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        user = db.scalars(select(User)).one()
        user.last_synced_at = utcnow() - timedelta(minutes=16)
        db.commit()
    accounts_route = snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    before = accounts_route.call_count
    client.get("/dashboard")
    assert accounts_route.call_count == before + 1
    with SessionLocal() as db:
        user = db.scalars(select(User)).one()
        assert user.last_synced_at is not None and utcnow() - user.last_synced_at < timedelta(minutes=1)


def test_demo_page_shows_every_state_without_sign_in(client: TestClient) -> None:
    resp = client.get("/demo")
    assert resp.status_code == 200
    page = resp.text
    assert "Demo:" in page and "made-up connections" in page
    for badge in ("badge broken", "badge stale", "badge healthy"):
        assert badge in page
    assert "maintenance mode" in page
    assert "Initial sync in progress" in page
    assert "Refresh status" not in page  # no actions on fixture data
    assert page.index("Northstar Trading") < page.index("Harbour Investing") < page.index("Maple Leaf Brokerage")


def test_demo_does_not_touch_the_database_or_snaptrade(client: TestClient) -> None:
    with respx.mock(assert_all_called=False) as router:
        client.get("/demo")
        assert router.calls.call_count == 0
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ConnectionSnapshot)) == 0
        assert db.scalar(select(func.count()).select_from(WebhookEvent)) == 0


def test_landing_page_links_to_demo(client: TestClient) -> None:
    assert 'href="/demo"' in client.get("/").text


@pytest.mark.parametrize("path", ["/", "/demo", "/privacy"])
def test_every_page_links_to_the_source_code(client: TestClient, path: str) -> None:
    # The application form takes only the app URL, so the app is how a reviewer finds the code.
    assert 'href="https://github.com/snider967/syncwatch"' in client.get(path).text


def test_missing_webhook_scope_is_explained(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    assert "notifications are off" not in client.get("/dashboard").text
    with SessionLocal() as db:
        row = db.scalars(select(OAuthToken)).one()
        row.scope = "openid email read"
        db.commit()
    assert "notifications are off" in client.get("/dashboard").text


def test_privacy_page_and_footer_link(client: TestClient) -> None:
    assert 'href="/privacy"' in client.get("/").text
    page = client.get("/privacy")
    assert page.status_code == 200 and "What it never stores" in page.text


def test_robots_txt_hides_private_pages(client: TestClient) -> None:
    body = client.get("/robots.txt").text
    assert "Disallow: /" in body and "Allow: /demo" in body


def test_favicon_is_served(client: TestClient) -> None:
    assert client.get("/static/favicon.svg").status_code == 200


def test_resync_after_disconnect_does_not_recreate_data(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    """A background re-sync racing a disconnect must not write rows for a deleted user."""
    from app.services import sync as sync_service
    from app.services.snaptrade_api import SnapTradeApi

    mock_data(snaptrade, [sample_connection()], [sample_account(recent(2))])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()

    class DeletesUserMidSync(SnapTradeApi):
        def list_accounts(self, access_token: str):  # type: ignore[no-untyped-def]
            result = super().list_accounts(access_token)
            with SessionLocal() as other:  # the disconnect lands while we're mid-sync
                from app.services.retention import delete_user_data

                delete_user_data(other, other.get(User, uid))  # type: ignore[arg-type]
                other.commit()
            return result

    with SessionLocal() as db:
        sync_service.refresh_user_snapshots(db, uid, api=DeletesUserMidSync())
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ConnectionSnapshot)) == 0
        assert db.scalar(select(func.count()).select_from(AccountSnapshot)) == 0


def test_deleted_connection_disappears_on_next_sync(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [sample_connection(), sample_connection(id="c2")], [sample_account(recent(2))])
    sign_in(client, snaptrade, signer)
    mock_data(snaptrade, [sample_connection()], [])
    client.post("/dashboard/refresh", data={"csrf_token": csrf(client)})
    with SessionLocal() as db:
        assert [c.connection_id for c in db.scalars(select(ConnectionSnapshot))] == ["conn-1"]
        assert db.scalar(select(func.count()).select_from(AccountSnapshot)) == 0


def test_demo_has_status_summary_and_time_tooltips(client: TestClient) -> None:
    page = client.get("/demo").text
    assert 'aria-label="Summary"' in page
    assert "1 broken" in page and "1 stale" in page and "3 healthy" in page
    assert '<time datetime="' in page and 'title="' in page and "UTC" in page


def test_closed_accounts_get_a_neutral_marker(client: TestClient) -> None:
    assert 'class="dot off"' in client.get("/demo").text


def test_assets_are_versioned_and_cached_immutably(client: TestClient) -> None:
    import re

    page = client.get("/").text
    match = re.search(r'href="(/static/style\.css\?v=[0-9a-f]{10})"', page)
    assert match, "stylesheet URL should carry a content hash"
    css = client.get(match.group(1))
    assert css.status_code == 200 and "immutable" in css.headers["cache-control"]


def test_pages_are_never_cached(client: TestClient) -> None:
    assert client.get("/").headers["cache-control"] == "no-store"
    assert client.get("/demo").headers["cache-control"] == "no-store"


def test_unversioned_static_requests_are_not_marked_immutable(client: TestClient) -> None:
    assert "immutable" not in client.get("/static/style.css").headers.get("cache-control", "")


def test_disconnect_without_confirmation_changes_nothing(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    revoke = snaptrade.post(REVOKE_URL).respond(status_code=200)
    resp = client.post("/settings/disconnect", data={"csrf_token": csrf(client)})
    assert resp.status_code == 400 and "Nothing was changed" in resp.text
    assert not revoke.called
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(User)) == 1


def test_disconnect_checkbox_is_required_in_the_form(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    assert 'name="confirm" value="yes" required' in client.get("/settings").text


def test_status_explainer_is_on_the_dashboard(client: TestClient) -> None:
    page = client.get("/demo").text
    assert "<details" in page and "What do these statuses mean?" in page


def test_404_keeps_the_signed_in_header(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    page = client.get("/does-not-exist")
    assert page.status_code == 404 and "Sign out" in page.text


def test_old_events_are_deleted_on_sync(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()
        db.add(
            WebhookEvent(
                webhook_id="old",
                user_id=uid,
                event_type="CONNECTION_FIXED",
                event_timestamp=utcnow() - timedelta(days=91),
            )
        )
        db.add(
            WebhookEvent(
                webhook_id="new",
                user_id=uid,
                event_type="CONNECTION_FIXED",
                event_timestamp=utcnow() - timedelta(days=89),
            )
        )
        db.commit()
    client.post("/dashboard/refresh", data={"csrf_token": csrf(client)})
    with SessionLocal() as db:
        assert [e.webhook_id for e in db.scalars(select(WebhookEvent))] == ["new"]


def test_privacy_page_states_retention(client: TestClient) -> None:
    assert "deleted after 90 days" in client.get("/privacy").text


def test_privacy_page_explains_automatic_deletion(client: TestClient) -> None:
    assert "deleted automatically 30 days" in client.get("/privacy").text


def test_link_preview_tags(client: TestClient) -> None:
    page = client.get("/").text
    assert 'property="og:title"' in page
    assert 'content="http://testserver/static/og-image.jpg"' in page
    assert client.get("/static/og-image.jpg").status_code == 200


def test_mid_sync_disconnect_is_noticed_even_when_user_already_loaded(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    from app.services import sync as sync_service
    from app.services.retention import delete_user_data
    from app.services.snaptrade_api import SnapTradeApi

    mock_data(snaptrade, [sample_connection()], [sample_account(recent(2))])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()

    class DisconnectsInAnotherSession(SnapTradeApi):
        def list_accounts(self, access_token: str):  # type: ignore[no-untyped-def]
            result = super().list_accounts(access_token)
            with SessionLocal() as other:
                delete_user_data(other, other.get(User, uid))  # type: ignore[arg-type]
                other.commit()
            return result

    with SessionLocal() as db:
        held = db.get(User, uid)  # the request holds the user (viewer.user), so it stays in the identity map
        sync_service.refresh_user_snapshots(db, uid, api=DisconnectsInAnotherSession())
        assert held is not None
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ConnectionSnapshot)) == 0


def test_failed_page_load_sync_backs_off_instead_of_retrying_every_load(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    # SnapTrade down: each attempt can cost ~40 s of timeouts, so don't repeat it on every page load.
    from app.services import sync as sync_service

    down = snaptrade.get(f"{API}/authorizations").respond(status_code=503)
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)  # the sign-in sync fails
    calls = down.call_count
    first = client.get("/dashboard").text
    second = client.get("/dashboard").text
    assert "load your connections from SnapTrade" in first and "load your connections from SnapTrade" in second
    assert down.call_count == calls  # neither load waited on SnapTrade again

    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()
    sync_service._failed_auto_refresh[uid] = utcnow() - sync_service.AUTO_REFRESH_BACKOFF
    client.get("/dashboard")
    assert down.call_count == calls + 1  # after the back-off, it tries again


def test_successful_sync_clears_the_back_off(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    from app.services import sync as sync_service

    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()
    sync_service.note_auto_refresh_failed(uid)
    assert sync_service.auto_refresh_backing_off(uid)
    client.post("/dashboard/refresh", data={"csrf_token": csrf(client)})
    assert not sync_service.auto_refresh_backing_off(uid)


def test_overlapping_syncs_for_one_user_do_not_collide(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A page-load sync and a webhook re-sync both find a brand-new connection. Without serializing the
    # write, both insert it and one fails on the unique constraint (a 500 on the dashboard).
    import threading

    from app.services import sync as sync_service

    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()
    mock_data(snaptrade, [sample_connection()], [sample_account(recent(2))])

    errors: list[BaseException] = []

    def other_sync() -> None:
        try:
            with SessionLocal() as db:
                sync_service.refresh_user_snapshots(db, uid)
        except BaseException as exc:
            errors.append(exc)

    real_get_settings = sync_service.get_settings
    started: list[threading.Thread] = []

    def get_settings_then_race():  # type: ignore[no-untyped-def]
        # Called mid-write, after the new rows are added but before they're flushed.
        if not started:
            t = threading.Thread(target=other_sync)
            started.append(t)
            t.start()
            t.join(timeout=1)  # without a lock, the other sync finishes here
        return real_get_settings()

    monkeypatch.setattr(sync_service, "get_settings", get_settings_then_race)
    with SessionLocal() as db:
        sync_service.refresh_user_snapshots(db, uid)
    started[0].join(timeout=10)
    assert not errors
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(ConnectionSnapshot)) == 1
        assert db.scalar(select(func.count()).select_from(AccountSnapshot)) == 1


def test_disconnect_during_a_sync_write_leaves_nothing_behind(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The disconnect lands after the sync checked the user still exists but before it commits.
    # Before: on Postgres the sync's insert hit a foreign-key error; on SQLite it left orphan rows.
    import threading

    from app.services import sync as sync_service

    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    token = csrf(client)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()
    mock_data(snaptrade, [sample_connection()], [sample_account(recent(2))])
    snaptrade.post(REVOKE_URL).respond(status_code=200)

    statuses: list[int] = []

    def disconnect() -> None:
        statuses.append(client.post("/settings/disconnect", data={"csrf_token": token, "confirm": "yes"}).status_code)

    real_get_settings = sync_service.get_settings
    started: list[threading.Thread] = []

    def get_settings_then_disconnect():  # type: ignore[no-untyped-def]
        if not started:
            t = threading.Thread(target=disconnect)
            started.append(t)
            t.start()
            t.join(timeout=1)  # without the lock, the disconnect finishes here
        return real_get_settings()

    monkeypatch.setattr(sync_service, "get_settings", get_settings_then_disconnect)
    with SessionLocal() as db:
        sync_service.refresh_user_snapshots(db, uid)
    started[0].join(timeout=10)
    assert statuses == [200]
    with SessionLocal() as db:
        assert db.get(User, uid) is None
        assert db.scalar(select(func.count()).select_from(ConnectionSnapshot)) == 0
        assert db.scalar(select(func.count()).select_from(AccountSnapshot)) == 0


def test_failed_manual_refresh_does_not_retry_on_the_redirect(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    mock_data(snaptrade, [], [])
    sign_in(client, snaptrade, signer)
    with SessionLocal() as db:
        user = db.scalars(select(User)).one()
        user.last_synced_at = utcnow() - timedelta(hours=1)  # old enough for a page-load sync
        db.commit()
    token = csrf(client)
    down = snaptrade.get(f"{API}/authorizations").respond(status_code=503)
    resp = client.post("/dashboard/refresh", data={"csrf_token": token})
    assert resp.headers["location"] == "/dashboard?notice=refresh_failed"
    calls = down.call_count
    client.get(resp.headers["location"])
    assert down.call_count == calls  # the redirect shows the saved snapshot instead of waiting again
