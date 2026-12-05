"""Failure paths: SnapTrade outages, malformed responses, tampered cookies, misconfiguration."""

from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from app.config import get_settings
from app.db import SessionLocal
from app.models import OAuthToken, User, WebSession, utcnow
from app.security import TokenCipher, cookie_name
from app.services.discovery import DiscoveryClient, DiscoveryError
from app.services.snaptrade_api import SnapTradeApi, SnapTradeApiError, parse_timestamp
from app.services.tokens import ApiUnauthorized, ReauthRequired, get_access_token
from tests.conftest import (
    API,
    DISCOVERY_DOC,
    ISSUER,
    JWKS_URL,
    TOKEN_URL,
    Signer,
    sample_account,
    sample_connection,
    sign_in,
)

OIDC = f"{ISSUER}/.well-known/openid-configuration"

# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={**DISCOVERY_DOC, "issuer": "https://evil.example"}),
        httpx.Response(200, json={k: v for k, v in DISCOVERY_DOC.items() if k != "token_endpoint"}),
        httpx.Response(200, json={**DISCOVERY_DOC, "code_challenge_methods_supported": ["plain"]}),
    ],
    ids=["server-error", "not-json", "wrong-issuer", "missing-endpoint", "no-s256"],
)
def test_bad_discovery_documents_are_refused(response: httpx.Response) -> None:
    with respx.mock() as router:
        router.get(OIDC).mock(return_value=response)
        with pytest.raises(DiscoveryError):
            DiscoveryClient().endpoints()


def test_discovery_network_error() -> None:
    with respx.mock() as router:
        router.get(OIDC).mock(side_effect=httpx.ConnectError("down"))
        with pytest.raises(DiscoveryError):
            DiscoveryClient().endpoints()


def test_discovery_is_cached() -> None:
    with respx.mock() as router:
        route = router.get(OIDC).respond(json=DISCOVERY_DOC)
        client = DiscoveryClient()
        client.endpoints()
        client.endpoints()
        assert route.call_count == 1


def test_unknown_kid_refetch_is_throttled(signer: Signer) -> None:
    with respx.mock() as router:
        router.get(OIDC).respond(json=DISCOVERY_DOC)
        jwks = router.get(JWKS_URL).respond(json={"keys": [signer.jwk()]})
        client = DiscoveryClient()
        for _ in range(5):
            with pytest.raises(DiscoveryError):
                client.signing_key("made-up-kid")
        # One initial fetch + one rotation refetch, no matter how many forged kids arrive.
        assert jwks.call_count == 2


def test_jwks_fetch_failure() -> None:
    with respx.mock() as router:
        router.get(OIDC).respond(json=DISCOVERY_DOC)
        router.get(JWKS_URL).respond(status_code=503)
        with pytest.raises(DiscoveryError):
            DiscoveryClient().signing_key("key-1")


# ---------------------------------------------------------------------------
# SnapTrade data API
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (401, {}, ApiUnauthorized),
        (429, {}, SnapTradeApiError),
        (500, {}, SnapTradeApiError),
        (200, "not json", SnapTradeApiError),
        (200, {"unexpected": "shape"}, SnapTradeApiError),
    ],
)
def test_api_errors_are_classified(status: int, body: Any, error: type[Exception]) -> None:
    with respx.mock() as router:
        kwargs = {"text": body} if isinstance(body, str) else {"json": body}
        router.get(f"{API}/authorizations").respond(status_code=status, **kwargs)
        with pytest.raises(error):
            SnapTradeApi().list_connections("token")


def test_api_network_error() -> None:
    with respx.mock() as router:
        router.get(f"{API}/accounts/all").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(SnapTradeApiError):
            SnapTradeApi().list_accounts("token")


def test_api_sends_only_the_bearer_token() -> None:
    with respx.mock() as router:
        route = router.get(f"{API}/accounts/all").respond(json={"results": []})
        SnapTradeApi().list_accounts("the-token")
        req = route.calls.last.request
        assert req.headers["authorization"] == "Bearer the-token"
        # No legacy signed-request parameters on an OAuth call.
        for forbidden in ("clientId", "userId", "userSecret", "timestamp", "consumerKey"):
            assert forbidden not in str(req.url)
        assert "signature" not in {k.lower() for k in req.headers}


def test_api_skips_malformed_items() -> None:
    with respx.mock() as router:
        router.get(f"{API}/accounts/all").respond(json={"results": [{"no": "id"}, "junk", sample_account(None)]})
        accounts = SnapTradeApi().list_accounts("t")
        assert [a.id for a in accounts] == ["acct-1"]


@pytest.mark.parametrize(
    "value",
    # The last two are valid ISO strings whose UTC conversion overflows the calendar.
    [None, "", "yesterday", 12345, "9999-12-31T23:59:59-23:59", "0001-01-01T00:00:00+23:59"],
)
def test_bad_timestamps_parse_to_none(value: Any) -> None:
    assert parse_timestamp(value) is None


def test_naive_timestamp_is_treated_as_utc() -> None:
    parsed = parse_timestamp("2026-12-01T10:00:00")
    assert parsed is not None and parsed.utcoffset() == timedelta(0)


# ---------------------------------------------------------------------------
# Sessions and cookies
# ---------------------------------------------------------------------------


def _signed_in(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection()])
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)


def test_tampered_cookie_is_ignored(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    _signed_in(client, snaptrade, signer)
    name = cookie_name(get_settings())
    value = client.cookies[name]
    client.cookies.set(name, value[:-2] + ("AA" if not value.endswith("AA") else "BB"))
    assert client.get("/dashboard").headers["location"] == "/"


def test_expired_session_is_ignored(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    _signed_in(client, snaptrade, signer)
    with SessionLocal() as db:
        db.execute(update(WebSession).values(expires_at=utcnow() - timedelta(seconds=1)))
        db.commit()
    assert client.get("/dashboard").headers["location"] == "/"


def test_session_id_is_not_stored_in_plain_text(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    _signed_in(client, snaptrade, signer)
    from itsdangerous import URLSafeSerializer

    raw_id = URLSafeSerializer(get_settings().session_secret, salt="syncwatch-session").loads(
        client.cookies[cookie_name(get_settings())]
    )
    with SessionLocal() as db:
        hashes = list(db.scalars(select(WebSession.id_hash)))
    assert raw_id not in hashes and len(hashes[0]) == 64


def test_wrong_encryption_key_cannot_read_tokens() -> None:
    a = TokenCipher(Fernet.generate_key().decode())
    b = TokenCipher(Fernet.generate_key().decode())
    with pytest.raises(RuntimeError):
        b.decrypt(a.encrypt("secret"))


def test_missing_encryption_key_fails_loudly() -> None:
    with pytest.raises(RuntimeError):
        TokenCipher("")


# ---------------------------------------------------------------------------
# Sign-in failure paths
# ---------------------------------------------------------------------------


def test_login_when_snaptrade_is_unreachable(client: TestClient) -> None:
    with respx.mock() as router:
        router.get(OIDC).respond(status_code=503)
        resp = client.get("/auth/login")
    assert resp.status_code == 502 and "reach SnapTrade" in resp.text


def test_login_when_not_configured(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "snaptrade_client_secret", "")
    resp = client.get("/auth/login")
    assert resp.status_code == 503


def test_callback_with_generic_error(client: TestClient, snaptrade: respx.MockRouter) -> None:
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(client.get("/auth/login").headers["location"]).query)["state"][0]
    resp = client.get("/auth/callback", params={"error": "server_error", "state": state})
    assert resp.status_code == 400 and "reported an error" in resp.text


def test_callback_without_code(client: TestClient, snaptrade: respx.MockRouter) -> None:
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(client.get("/auth/login").headers["location"]).query)["state"][0]
    resp = client.get("/auth/callback", params={"state": state})
    assert resp.status_code == 400 and "authorization code" in resp.text


def test_sign_in_still_works_if_first_sync_fails(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    snaptrade.get(f"{API}/authorizations").respond(status_code=500)
    snaptrade.get(f"{API}/accounts/all").respond(status_code=500)
    sign_in(client, snaptrade, signer)
    page = client.get("/dashboard")
    assert page.status_code == 200 and "load your connections" in page.text


def test_returning_user_is_updated_not_duplicated(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    _signed_in(client, snaptrade, signer)
    other = TestClient(client.app, follow_redirects=False)
    sign_in(other, snaptrade, signer, email="new@example.com", email_verified=False)
    with SessionLocal() as db:
        users = list(db.scalars(select(User)))
    assert len(users) == 1
    assert users[0].email == "new@example.com" and users[0].email_verified is False


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def test_missing_refresh_token_means_reauth(snaptrade: respx.MockRouter) -> None:
    from app.services.oauth import TokenResponse
    from app.services.tokens import save_tokens

    with SessionLocal() as db:
        user = User(snaptrade_sub="no-refresh")
        db.add(user)
        db.flush()
        save_tokens(db, user.id, TokenResponse("a", None, 60, "read", raw={}))
        db.get(OAuthToken, user.id).expires_at = utcnow() - timedelta(minutes=5)  # type: ignore[union-attr]
        db.commit()
        route = snaptrade.post(TOKEN_URL).respond(json={})
        with pytest.raises(ReauthRequired):
            get_access_token(db, user.id)
        assert not route.called
        db.expire_all()
        assert db.get(OAuthToken, user.id) is None


def test_missing_expires_in_assumes_short_lifetime() -> None:
    from app.services.oauth import TokenResponse
    from app.services.tokens import save_tokens

    with SessionLocal() as db:
        user = User(snaptrade_sub="no-expiry")
        db.add(user)
        db.flush()
        row = save_tokens(db, user.id, TokenResponse("a", "r", None, "read", raw={}))
        assert timedelta(minutes=4) < row.expires_at - utcnow() <= timedelta(minutes=5)


def test_token_response_repr_hides_tokens() -> None:
    from app.services.oauth import TokenResponse

    text = repr(TokenResponse("secret-access", "secret-refresh", 60, "read", raw={"x": 1}))
    assert "secret" not in text


def test_oauth_error_does_not_echo_error_description(snaptrade: respx.MockRouter) -> None:
    from app.services.oauth import OAuthError, SnapTradeOAuthClient

    snaptrade.post(TOKEN_URL).respond(
        status_code=400, json={"error": "invalid_request", "error_description": "code=SENSITIVE"}
    )
    with pytest.raises(OAuthError) as exc:
        SnapTradeOAuthClient().exchange_code(code="c", code_verifier="v")
    assert "SENSITIVE" not in str(exc.value) and "invalid_request" in str(exc.value)


# ---------------------------------------------------------------------------
# Webhook route limits and health check
# ---------------------------------------------------------------------------


def test_oversized_webhook_is_rejected(client: TestClient) -> None:
    resp = client.post("/webhooks/snaptrade", content=b"x" * (64 * 1024 + 1), headers={"Signature": "x"})
    assert resp.status_code == 413


def test_healthz_reports_database_outage(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.main as main

    class Broken:
        def __enter__(self) -> "Broken":
            raise RuntimeError("db down")

        def __exit__(self, *a: object) -> None:
            return None

    monkeypatch.setattr(main, "SessionLocal", lambda: Broken())
    resp = client.get("/healthz/db")
    assert resp.status_code == 503 and resp.json()["db"] == "unreachable"
    # Liveness doesn't touch the database: Render checks it every ~5 s, which would keep Neon's
    # free compute awake around the clock, and a DB outage shouldn't restart a healthy process.
    assert client.get("/healthz").status_code == 200


def test_webhook_404_is_json(client: TestClient) -> None:
    resp = client.get("/webhooks/nope")
    assert resp.status_code == 404 and resp.json() == {"ok": False}


# ---------------------------------------------------------------------------
# First review pass: fail safe on outages and bad data (D-028)
# ---------------------------------------------------------------------------


def test_discovery_outage_during_code_exchange_is_a_friendly_error(
    client: TestClient, snaptrade: respx.MockRouter
) -> None:
    from urllib.parse import parse_qs, urlparse

    from app.services.discovery import discovery

    state = parse_qs(urlparse(client.get("/auth/login").headers["location"]).query)["state"][0]
    discovery.reset()  # force a fresh discovery fetch, which now fails
    snaptrade.get(OIDC).respond(status_code=503)
    resp = client.get("/auth/callback", params={"code": "c", "state": state})
    assert resp.status_code == 400 and "accept the sign-in" in resp.text


def test_discovery_outage_during_refresh_keeps_the_user_signed_in(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    from app.services.discovery import discovery

    _signed_in(client, snaptrade, signer)
    with SessionLocal() as db:
        db.scalars(select(OAuthToken)).one().expires_at = utcnow() - timedelta(minutes=5)
        db.commit()
    discovery.reset()
    snaptrade.get(OIDC).respond(status_code=503)
    token = client.get("/settings").text.split('name="csrf_token" value="')[1].split('"')[0]
    resp = client.post("/dashboard/refresh", data={"csrf_token": token})
    assert resp.headers["location"].endswith("refresh_failed")
    with SessionLocal() as db:
        assert db.scalars(select(OAuthToken)).first() is not None  # tokens kept for a retry


def _corrupt_tokens() -> None:
    other = TokenCipher(Fernet.generate_key().decode())
    with SessionLocal() as db:
        row = db.scalars(select(OAuthToken)).one()
        row.access_token_encrypted = other.encrypt("a")
        row.refresh_token_encrypted = other.encrypt("r")
        row.expires_at = utcnow() - timedelta(minutes=5)
        db.commit()


def test_changed_encryption_key_signs_user_out_instead_of_crashing(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    _signed_in(client, snaptrade, signer)
    token = client.get("/settings").text.split('name="csrf_token" value="')[1].split('"')[0]
    _corrupt_tokens()
    resp = client.post("/dashboard/refresh", data={"csrf_token": token})
    assert resp.status_code == 401 and "sign in again" in resp.text.lower()
    with SessionLocal() as db:
        assert db.scalars(select(OAuthToken)).first() is None


def test_disconnect_with_undecryptable_token_still_deletes_data(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    _signed_in(client, snaptrade, signer)
    token = client.get("/settings").text.split('name="csrf_token" value="')[1].split('"')[0]
    _corrupt_tokens()
    revoke = snaptrade.post("https://api.snaptrade.com/oauth/revoke_token/").respond(status_code=200)
    resp = client.post("/settings/disconnect", data={"csrf_token": token, "confirm": "yes"})
    assert resp.status_code == 200 and "SnapTrade Dashboard" in resp.text
    assert not revoke.called
    with SessionLocal() as db:
        assert db.scalars(select(User)).first() is None


def test_non_ascii_csrf_token_is_a_403_not_a_crash(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    _signed_in(client, snaptrade, signer)
    assert client.post("/dashboard/refresh", data={"csrf_token": "café-ünïcode"}).status_code == 403


def test_non_ascii_webhook_signature_is_a_401_not_a_crash(client: TestClient) -> None:
    body = b'{"schemaVersion":"oauth_v1"}'
    resp = client.post("/webhooks/snaptrade", content=body, headers={"Signature": "caf\xe9".encode("latin-1")})
    assert resp.status_code == 401


def test_anonymous_session_is_short_lived(client: TestClient, snaptrade: respx.MockRouter) -> None:
    client.get("/auth/login")
    with SessionLocal() as db:
        ws = db.scalars(select(WebSession)).one()
    assert ws.user_id is None and ws.expires_at - utcnow() <= timedelta(hours=1)


def test_signed_in_session_lasts_the_configured_ttl(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    _signed_in(client, snaptrade, signer)
    with SessionLocal() as db:
        ws = db.scalars(select(WebSession)).one()
    assert ws.user_id is not None and ws.expires_at - utcnow() > timedelta(hours=11)


def test_expired_sessions_are_purged_on_sign_in_attempts(client: TestClient, snaptrade: respx.MockRouter) -> None:
    from app.security import create_session

    with SessionLocal() as db:
        _, old = create_session(db)
        old.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    client.get("/auth/login")
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(WebSession)) == 1  # only the fresh one


def test_parsers_survive_unexpected_shapes() -> None:
    from app.services.snaptrade_api import parse_account, parse_connection

    c = parse_connection({"id": "c1", "brokerage": "not-an-object", "disabled": "yes"})
    assert c.brokerage_name == "Unknown brokerage" and c.disabled is False
    a = parse_account({"id": "a1", "sync_status": ["junk"], "kind": 7, "status": {"x": 1}})
    assert a.holdings_last_sync is None and a.kind == "investment" and a.status is None


def test_parsers_clip_values_to_column_sizes() -> None:
    from app.services.snaptrade_api import parse_account, parse_connection

    c = parse_connection({"id": "c1", "brokerage": {"display_name": "B" * 1000}})
    assert len(c.brokerage_name) == 255
    a = parse_account({"id": "a1", "sync_status": {"transactions": {"last_successful_sync": "2026-12-04T10:00:00Z"}}})
    assert a.transactions_last_sync == "2026-12-04"


def test_nul_bytes_from_the_api_store_cleanly_on_any_database(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    # Postgres refuses NUL in text columns; one stray byte would fail every sync for this user.
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection(brokerage={"display_name": "Nor\x00th"})])
    account = sample_account(None, display_name="Ma\x00rgin", masked_account_number="****3\x00388", status="op\x00en")
    snaptrade.get(f"{API}/accounts/all").respond(json={"results": [account]})
    sign_in(client, snaptrade, signer)
    page = client.get("/dashboard")
    assert page.status_code == 200 and "North" in page.text and "Margin" in page.text and "3388" in page.text


def test_only_https_logo_urls_are_kept() -> None:
    from app.services.snaptrade_api import parse_connection

    assert (
        parse_connection({"id": "c", "brokerage": {"aws_s3_logo_url": "javascript:alert(1)"}}).brokerage_logo_url
        is None
    )
    assert parse_connection({"id": "c", "brokerage": {"aws_s3_logo_url": "http://x/l.png"}}).brokerage_logo_url is None
    good = parse_connection({"id": "c", "brokerage": {"aws_s3_logo_url": "https://x/l.png"}})
    assert good.brokerage_logo_url == "https://x/l.png"


def test_long_values_store_cleanly_on_any_database(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    snaptrade.get(f"{API}/authorizations").respond(json=[sample_connection(brokerage={"display_name": "N" * 900})])
    snaptrade.get(f"{API}/accounts/all").respond(
        json={"results": [sample_account(None, display_name="A" * 900, status="s" * 99)]}
    )
    sign_in(client, snaptrade, signer)
    assert client.get("/dashboard").status_code == 200


def test_non_https_endpoint_in_discovery_is_refused() -> None:
    with respx.mock() as router:
        router.get(OIDC).respond(json={**DISCOVERY_DOC, "token_endpoint": "http://api.snaptrade.com/oauth/token/"})
        with pytest.raises(DiscoveryError):
            DiscoveryClient().endpoints()


@pytest.mark.parametrize("bad", [["not", "a", "dict"], {"keys": "nope"}, {"no_keys": []}])
def test_malformed_jwks_is_refused(bad: Any) -> None:
    with respx.mock() as router:
        router.get(OIDC).respond(json=DISCOVERY_DOC)
        router.get(JWKS_URL).respond(json=bad)
        with pytest.raises(DiscoveryError):
            DiscoveryClient().signing_key("key-1")


def test_jwks_is_refreshed_daily_and_withdrawn_keys_stop_working(
    signer: Signer, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.discovery as disco

    with respx.mock() as router:
        router.get(OIDC).respond(json=DISCOVERY_DOC)
        jwks = router.get(JWKS_URL)
        jwks.side_effect = [
            httpx.Response(200, json={"keys": [signer.jwk()]}),
            httpx.Response(200, json={"keys": []}),  # SnapTrade withdrew the key
            httpx.Response(200, json={"keys": []}),  # the unknown-kid refetch sees the same
        ]
        client = DiscoveryClient()
        assert client.signing_key("key-1")["kid"] == "key-1"
        clock = disco.time.monotonic() + disco.JWKS_TTL_SECONDS + 1
        monkeypatch.setattr(disco.time, "monotonic", lambda: clock)
        with pytest.raises(DiscoveryError):
            client.signing_key("key-1")


def test_stale_jwks_is_kept_if_refresh_fails(signer: Signer, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.services.discovery as disco

    with respx.mock() as router:
        router.get(OIDC).respond(json=DISCOVERY_DOC)
        jwks = router.get(JWKS_URL)
        jwks.side_effect = [httpx.Response(200, json={"keys": [signer.jwk()]}), httpx.Response(503)]
        client = DiscoveryClient()
        client.signing_key("key-1")
        clock = disco.time.monotonic() + disco.JWKS_TTL_SECONDS + 1
        monkeypatch.setattr(disco.time, "monotonic", lambda: clock)
        assert client.signing_key("key-1")["kid"] == "key-1"


def test_oversized_chunked_webhook_is_rejected_without_content_length(client: TestClient) -> None:
    def chunks():  # type: ignore[no-untyped-def]
        for _ in range(70):
            yield b"x" * 1024

    resp = client.post("/webhooks/snaptrade", content=chunks(), headers={"Signature": "x"})
    assert resp.status_code == 413


def test_unexpected_error_shows_a_friendly_page(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.routes.dashboard as dash
    from app.main import app as asgi_app

    def boom(now: object) -> None:
        raise ValueError("bug")

    monkeypatch.setattr(dash, "build_demo", boom)
    resp = TestClient(asgi_app, raise_server_exceptions=False).get("/demo")
    assert resp.status_code == 500 and "unexpected error" in resp.text and "Traceback" not in resp.text
    # The 500 handler runs outside the middleware stack; headers must still be there.
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
    assert resp.headers["cache-control"] == "no-store"


def test_unexpected_webhook_error_is_a_plain_500_so_snaptrade_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.routes.webhooks as hooks
    from app.main import app as asgi_app

    def boom(*a: object, **k: object) -> None:
        raise ValueError("bug")

    monkeypatch.setattr(hooks.webhook_service, "verify_and_parse", boom)
    resp = TestClient(asgi_app, raise_server_exceptions=False).post("/webhooks/snaptrade", content=b"{}")
    assert resp.status_code == 500 and resp.json() == {"ok": False}


def test_head_requests_work_for_uptime_monitors(client: TestClient) -> None:
    assert client.head("/healthz").status_code == 200
    assert client.head("/").status_code == 200


def test_failed_first_load_does_not_claim_there_are_no_connections(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    snaptrade.get(f"{API}/authorizations").respond(status_code=500)
    snaptrade.get(f"{API}/accounts/all").respond(status_code=500)
    sign_in(client, snaptrade, signer)
    page = client.get("/dashboard").text
    assert "load your connections" in page and "No connections yet" not in page


def test_rate_limiter_forgets_idle_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.security as sec

    limiter = sec.SlidingWindowLimiter(limit=5, window_seconds=60)
    clock = [1000.0]
    monkeypatch.setattr(sec.time, "monotonic", lambda: clock[0])
    for i in range(limiter.SWEEP_EVERY - 1):
        limiter.allow(f"ip-{i}")
    assert len(limiter._hits) == limiter.SWEEP_EVERY - 1
    clock[0] += 61  # every key is now idle
    limiter.allow("fresh")  # this call triggers a sweep
    assert set(limiter._hits) == {"fresh"}


def test_rate_limiter_still_limits_after_sweeps() -> None:
    from app.security import SlidingWindowLimiter

    limiter = SlidingWindowLimiter(limit=3, window_seconds=60)
    results = [limiter.allow("same") for _ in range(5)]
    assert results == [True, True, True, False, False]


def test_cross_origin_isolation_headers(client: TestClient) -> None:
    h = client.get("/").headers
    assert h["cross-origin-opener-policy"] == "same-origin"
    assert h["cross-origin-resource-policy"] == "same-origin"


# Real responses captured from SnapTrade on 2026-12-05 with deliberately fake credentials.
REAL_INVALID_CLIENT = {"error": "invalid_client"}
REAL_API_401 = {
    "detail": "Given token not valid for any token type",
    "code": "0000",
    "messages": [{"token_class": "AccessToken", "token_type": "access", "message": "Token is invalid"}],
    "status_code": 401,
}


def test_real_invalid_client_response_keeps_tokens_and_logs_loudly(
    snaptrade: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from app.services.oauth import TokenResponse
    from app.services.tokens import save_tokens

    snaptrade.post(TOKEN_URL).respond(status_code=401, json=REAL_INVALID_CLIENT)
    with SessionLocal() as db:
        user = User(snaptrade_sub="ic")
        db.add(user)
        db.flush()
        save_tokens(db, user.id, TokenResponse("a", "r", 60, "read", raw={}))
        db.get(OAuthToken, user.id).expires_at = utcnow() - timedelta(minutes=5)  # type: ignore[union-attr]
        db.commit()
        from app.services.oauth import OAuthError

        with caplog.at_level(logging.ERROR, logger="syncwatch.oauth"), pytest.raises(OAuthError) as exc:
            get_access_token(db, user.id)
        assert not isinstance(exc.value, ReauthRequired)
        assert db.get(OAuthToken, user.id) is not None  # not the user's fault: tokens kept
    assert "client credentials" in caplog.text


def test_real_api_401_body_is_treated_as_unauthorized() -> None:
    with respx.mock() as router:
        router.get(f"{API}/authorizations").respond(status_code=401, json=REAL_API_401)
        with pytest.raises(ApiUnauthorized):
            SnapTradeApi().list_connections("junk")
