"""Refresh rotation, failure handling, the 401 retry rule, and refresh coordination."""

import threading
import time
from datetime import timedelta

import pytest
import respx
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import OAuthToken, User, utcnow
from app.security import get_cipher
from app.services.oauth import TokenResponse, TransientOAuthError
from app.services.tokens import (
    ApiUnauthorized,
    ReauthRequired,
    call_with_token,
    get_access_token,
    save_tokens,
)
from tests.conftest import TOKEN_URL


def make_user(db: Session, expired: bool = True) -> int:
    user = User(snaptrade_sub="sub-1")
    db.add(user)
    db.flush()
    save_tokens(db, user.id, TokenResponse("old-access", "old-refresh", 3600, "read", raw={}))
    if expired:
        row = db.get(OAuthToken, user.id)
        assert row is not None
        row.expires_at = utcnow() - timedelta(minutes=1)
    db.commit()
    return user.id


def stored(db: Session, user_id: int) -> tuple[str, str | None]:
    db.expire_all()
    row = db.get(OAuthToken, user_id)
    assert row is not None
    c = get_cipher()
    return c.decrypt(row.access_token_encrypted), (
        c.decrypt(row.refresh_token_encrypted) if row.refresh_token_encrypted else None
    )


def test_valid_token_is_used_without_refresh(snaptrade: respx.MockRouter) -> None:
    route = snaptrade.post(TOKEN_URL).respond(json={})
    with SessionLocal() as db:
        uid = make_user(db, expired=False)
        assert get_access_token(db, uid) == "old-access"
    assert not route.called


def test_refresh_rotates_and_saves_new_pair(snaptrade: respx.MockRouter) -> None:
    route = snaptrade.post(TOKEN_URL).respond(
        json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 600, "scope": "read"}
    )
    with SessionLocal() as db:
        uid = make_user(db)
        assert get_access_token(db, uid) == "new-access"
        assert stored(db, uid) == ("new-access", "new-refresh")
    body = route.calls.last.request.content
    assert b"grant_type=refresh_token" in body and b"refresh_token=old-refresh" in body


def test_refresh_without_scope_keeps_the_granted_scope(snaptrade: respx.MockRouter) -> None:
    # RFC 6749 §5.1: `scope` may be omitted when unchanged. Saving "" would make the dashboard
    # claim the webhook permission was never granted, after the first refresh.
    snaptrade.post(TOKEN_URL).respond(json={"access_token": "new-access", "refresh_token": "new-refresh"})
    with SessionLocal() as db:
        user = User(snaptrade_sub="sub-1")
        db.add(user)
        db.flush()
        save_tokens(db, user.id, TokenResponse("a", "r", 3600, "openid email read webhook", raw={}))
        row = db.get(OAuthToken, user.id)
        assert row is not None
        row.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
        assert get_access_token(db, user.id) == "new-access"
        db.expire_all()
        row = db.get(OAuthToken, user.id)
        assert row is not None and row.scope == "openid email read webhook"


def test_refresh_without_a_new_refresh_token_keeps_the_old_one(snaptrade: respx.MockRouter) -> None:
    # Dropping it would sign the user out at the next expiry even if the old token still works.
    snaptrade.post(TOKEN_URL).respond(json={"access_token": "new-access", "expires_in": 3600})
    with SessionLocal() as db:
        uid = make_user(db)
        assert get_access_token(db, uid) == "new-access"
        assert stored(db, uid) == ("new-access", "old-refresh")


def test_new_sign_in_without_a_refresh_token_drops_the_old_grants_token() -> None:
    with SessionLocal() as db:
        uid = make_user(db, expired=False)
        save_tokens(db, uid, TokenResponse("signin-access", None, 3600, "read", raw={}))
        db.commit()
        assert stored(db, uid) == ("signin-access", None)


def test_code_exchange_without_scope_records_the_requested_scope() -> None:
    from app.config import get_settings

    with SessionLocal() as db:
        user = User(snaptrade_sub="sub-1")
        db.add(user)
        db.flush()
        row = save_tokens(db, user.id, TokenResponse("a", "r", 3600, "", raw={}))
        assert row.scope == get_settings().oauth_scopes


def test_invalid_grant_clears_tokens(snaptrade: respx.MockRouter) -> None:
    snaptrade.post(TOKEN_URL).respond(json={"error": "invalid_grant"}, status_code=400)
    with SessionLocal() as db:
        uid = make_user(db)
        with pytest.raises(ReauthRequired):
            get_access_token(db, uid)
        db.expire_all()
        assert db.get(OAuthToken, uid) is None


def test_server_error_keeps_tokens(snaptrade: respx.MockRouter) -> None:
    snaptrade.post(TOKEN_URL).respond(status_code=503)
    with SessionLocal() as db:
        uid = make_user(db)
        with pytest.raises(TransientOAuthError):
            get_access_token(db, uid)
        assert stored(db, uid) == ("old-access", "old-refresh")


def test_network_error_keeps_tokens(snaptrade: respx.MockRouter) -> None:
    import httpx

    snaptrade.post(TOKEN_URL).mock(side_effect=httpx.ConnectError("down"))
    with SessionLocal() as db:
        uid = make_user(db)
        with pytest.raises(TransientOAuthError):
            get_access_token(db, uid)
        assert stored(db, uid) == ("old-access", "old-refresh")


def test_401_refreshes_once_and_retries_once(snaptrade: respx.MockRouter) -> None:
    route = snaptrade.post(TOKEN_URL).respond(
        json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 600}
    )
    seen: list[str] = []

    def api_call(token: str) -> str:
        seen.append(token)
        if token == "old-access":
            raise ApiUnauthorized()
        return "data"

    with SessionLocal() as db:
        uid = make_user(db, expired=False)
        assert call_with_token(db, uid, api_call) == "data"
    assert seen == ["old-access", "new-access"]
    assert route.call_count == 1


def test_second_401_is_not_retried_again(snaptrade: respx.MockRouter) -> None:
    route = snaptrade.post(TOKEN_URL).respond(
        json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 600}
    )
    calls = []

    def always_401(token: str) -> str:
        calls.append(token)
        raise ApiUnauthorized()

    with SessionLocal() as db:
        uid = make_user(db, expired=False)
        with pytest.raises(ApiUnauthorized):
            call_with_token(db, uid, always_401)
        assert stored(db, uid)[0] == "new-access"  # tokens are not cleared just for a 401
    assert len(calls) == 2 and route.call_count == 1


def test_concurrent_requests_share_one_refresh(snaptrade: respx.MockRouter) -> None:
    """Two threads see an expired token at once; only one refresh may hit SnapTrade."""

    def slow_refresh(request: object) -> respx.MockResponse:
        time.sleep(0.2)  # widen the race window
        return respx.MockResponse(
            json={"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 600}
        )

    route = snaptrade.post(TOKEN_URL).mock(side_effect=slow_refresh)
    with SessionLocal() as db:
        uid = make_user(db)

    results: list[str] = []
    errors: list[BaseException] = []

    def worker() -> None:
        with SessionLocal() as db:
            try:
                results.append(get_access_token(db, uid))
            except BaseException as exc:  # surface failures to the main thread
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert results == ["new-access", "new-access"]
    assert route.call_count == 1


def test_no_tokens_means_reauth() -> None:
    with SessionLocal() as db:
        user = User(snaptrade_sub="nobody")
        db.add(user)
        db.commit()
        with pytest.raises(ReauthRequired):
            get_access_token(db, user.id)
