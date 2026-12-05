"""Sign in with SnapTrade: state, PKCE, nonce, ID token, session rotation."""

import base64
import hashlib
import time
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from app.db import SessionLocal
from app.models import AuthAttempt, OAuthToken, User, utcnow
from tests.conftest import AUTHZ, ISSUER, JWKS_URL, SUB, TOKEN_URL, Signer, sign_in


def start_login(client: TestClient) -> dict[str, str]:
    resp = client.get("/auth/login")
    assert resp.status_code == 303
    url = urlparse(resp.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == AUTHZ
    return {k: v[0] for k, v in parse_qs(url.query).items()}


def token_response(signer: Signer, nonce: str, **claims: object) -> dict[str, object]:
    return {
        "access_token": "access-1",
        "refresh_token": "refresh-1",
        "expires_in": 3600,
        "scope": "openid email read webhook",
        "id_token": signer.id_token(nonce, **claims),
    }


def test_login_redirect_has_pkce_state_nonce_and_scopes(client: TestClient, snaptrade: respx.MockRouter) -> None:
    params = start_login(client)
    assert params["response_type"] == "code"
    assert params["client_id"] == "test-client"
    assert params["redirect_uri"] == "http://testserver/auth/callback"
    assert params["scope"] == "openid email read webhook"
    assert params["code_challenge_method"] == "S256"
    assert len(params["state"]) >= 32 and len(params["nonce"]) >= 32

    with SessionLocal() as db:
        attempt = db.get(AuthAttempt, params["state"])
        assert attempt is not None and attempt.nonce == params["nonce"]
        expected = base64.urlsafe_b64encode(hashlib.sha256(attempt.code_verifier.encode()).digest()).rstrip(b"=")
        assert params["code_challenge"] == expected.decode()


def test_full_sign_in_creates_user_and_encrypts_tokens(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    snaptrade.get("https://api.snaptrade.com/authorizations").respond(json=[])
    snaptrade.get("https://api.snaptrade.com/accounts/all").respond(json={"results": []})
    pre_login_cookie = None
    params = start_login(client)
    pre_login_cookie = dict(client.cookies)
    token_route = snaptrade.post(TOKEN_URL).respond(json=token_response(signer, params["nonce"]))

    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"], "iss": ISSUER})
    assert resp.status_code == 303 and resp.headers["location"] == "/dashboard"

    # Code exchange sent the PKCE verifier and used HTTP Basic client auth.
    sent = token_route.calls.last.request
    assert b"code_verifier=" in sent.content and b"grant_type=authorization_code" in sent.content
    assert sent.headers["authorization"].startswith("Basic ")

    # Session rotated at login.
    assert dict(client.cookies) != pre_login_cookie

    with SessionLocal() as db:
        user = db.scalars(select(User)).one()
        assert user.snaptrade_sub == SUB and user.email_verified is True
        tok = db.get(OAuthToken, user.id)
        assert tok is not None
        assert "access-1" not in tok.access_token_encrypted
        assert tok.refresh_token_encrypted and "refresh-1" not in tok.refresh_token_encrypted
    assert client.get("/dashboard").status_code == 200


def test_callback_without_state_is_rejected(client: TestClient, snaptrade: respx.MockRouter) -> None:
    start_login(client)
    resp = client.get("/auth/callback", params={"code": "c"})
    assert resp.status_code == 400


def test_mismatched_state_is_rejected(client: TestClient, snaptrade: respx.MockRouter) -> None:
    start_login(client)
    token_route = snaptrade.post(TOKEN_URL).respond(json={})
    resp = client.get("/auth/callback", params={"code": "c", "state": "not-the-state"})
    assert resp.status_code == 400
    assert not token_route.called


def test_state_with_nul_byte_is_rejected_not_a_500(client: TestClient, snaptrade: respx.MockRouter) -> None:
    # Postgres refuses NUL in text parameters; the state goes straight into a query.
    start_login(client)
    resp = client.get("/auth/callback", params={"code": "c", "state": "abc\x00def"})
    assert resp.status_code == 400


def test_state_from_another_browser_is_rejected(client: TestClient, snaptrade: respx.MockRouter) -> None:
    params = start_login(client)
    other_browser = TestClient(client.app, follow_redirects=False)
    other_browser.get("/auth/login")
    resp = other_browser.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert resp.status_code == 400


def test_reused_state_is_rejected(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    params = start_login(client)
    snaptrade.post(TOKEN_URL).respond(json={"error": "invalid_grant"}, status_code=400)
    first = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert first.status_code == 400
    second = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert second.status_code == 400
    assert "already used" in second.text


def test_expired_state_is_rejected(client: TestClient, snaptrade: respx.MockRouter) -> None:
    params = start_login(client)
    with SessionLocal() as db:
        db.execute(
            update(AuthAttempt)
            .where(AuthAttempt.state == params["state"])
            .values(created_at=utcnow() - timedelta(minutes=11))
        )
        db.commit()
    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert resp.status_code == 400 and "expired" in resp.text


def test_error_callback_consumes_state_without_exchanging(client: TestClient, snaptrade: respx.MockRouter) -> None:
    params = start_login(client)
    token_route = snaptrade.post(TOKEN_URL).respond(json={})
    resp = client.get("/auth/callback", params={"error": "access_denied", "state": params["state"]})
    assert resp.status_code == 400 and "declined" in resp.text
    assert not token_route.called
    with SessionLocal() as db:
        attempt = db.get(AuthAttempt, params["state"])
        assert attempt is not None and attempt.consumed_at is not None


def test_error_callback_with_bad_state_is_rejected_first(client: TestClient, snaptrade: respx.MockRouter) -> None:
    start_login(client)
    resp = client.get("/auth/callback", params={"error": "access_denied", "state": "forged"})
    assert resp.status_code == 400 and "declined" not in resp.text


def test_wrong_iss_parameter_is_rejected(client: TestClient, snaptrade: respx.MockRouter) -> None:
    params = start_login(client)
    token_route = snaptrade.post(TOKEN_URL).respond(json={})
    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"], "iss": "https://evil.example"})
    assert resp.status_code == 400 and not token_route.called


def _callback_with_claims(client: TestClient, snaptrade: respx.MockRouter, signer: Signer, **claims: object) -> int:
    params = start_login(client)
    snaptrade.post(TOKEN_URL).respond(json=token_response(signer, params["nonce"], **claims))
    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    return resp.status_code


def test_bad_nonce_is_rejected(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    params = start_login(client)
    snaptrade.post(TOKEN_URL).respond(json=token_response(signer, "some-other-nonce"))
    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert resp.status_code == 400
    with SessionLocal() as db:
        assert db.scalars(select(User)).first() is None


def test_wrong_audience_is_rejected(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    assert _callback_with_claims(client, snaptrade, signer, aud="someone-else") == 400


def test_wrong_issuer_claim_is_rejected(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    assert _callback_with_claims(client, snaptrade, signer, iss="https://evil.example") == 400


def test_expired_id_token_is_rejected(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    now = int(time.time())
    assert _callback_with_claims(client, snaptrade, signer, iat=now - 3600, exp=now - 1800) == 400


def test_old_iat_is_rejected(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    now = int(time.time())
    assert _callback_with_claims(client, snaptrade, signer, iat=now - 1200, exp=now + 300) == 400


def test_missing_id_token_is_rejected(client: TestClient, snaptrade: respx.MockRouter) -> None:
    params = start_login(client)
    snaptrade.post(TOKEN_URL).respond(json={"access_token": "a", "refresh_token": "r", "expires_in": 60})
    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert resp.status_code == 400


def test_unsigned_token_is_rejected(client: TestClient, snaptrade: respx.MockRouter) -> None:
    params = start_login(client)
    forged = jwt.encode(
        {"iss": ISSUER, "sub": SUB, "aud": "test-client", "nonce": params["nonce"]},
        key=None,
        algorithm="none",
        headers={"kid": "key-1"},
    )
    snaptrade.post(TOKEN_URL).respond(json={"access_token": "a", "id_token": forged})
    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert resp.status_code == 400


def test_unknown_kid_triggers_jwks_refetch(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    rotated = Signer(kid="key-2")
    snaptrade.get("https://api.snaptrade.com/authorizations").respond(json=[])
    snaptrade.get("https://api.snaptrade.com/accounts/all").respond(json={"results": []})
    # First JWKS fetch only knows the old key; after rotation, the second fetch has the new one.
    jwks_route = snaptrade.get(JWKS_URL)
    jwks_route.side_effect = [
        respx.MockResponse(json={"keys": [signer.jwk()]}),
        respx.MockResponse(json={"keys": [signer.jwk(), rotated.jwk()]}),
    ]
    params = start_login(client)
    snaptrade.post(TOKEN_URL).respond(json=token_response(rotated, params["nonce"]))
    resp = client.get("/auth/callback", params={"code": "c", "state": params["state"]})
    assert resp.status_code == 303
    assert jwks_route.call_count == 2


def test_logout_requires_csrf_and_clears_session(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    snaptrade.get("https://api.snaptrade.com/authorizations").respond(json=[])
    snaptrade.get("https://api.snaptrade.com/accounts/all").respond(json={"results": []})
    sign_in(client, snaptrade, signer)
    assert client.post("/auth/logout", data={"csrf_token": "wrong"}).status_code == 403
    page = client.get("/settings").text
    token = page.split('name="csrf_token" value="')[1].split('"')[0]
    resp = client.post("/auth/logout", data={"csrf_token": token})
    assert resp.status_code == 303
    assert client.get("/dashboard").status_code == 303  # back to landing


def test_login_is_rate_limited(client: TestClient, snaptrade: respx.MockRouter) -> None:
    codes = [client.get("/auth/login").status_code for _ in range(25)]
    assert 429 in codes


def test_multiple_audiences_require_matching_azp(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    assert _callback_with_claims(client, snaptrade, signer, aud=["test-client", "other"], azp="other") == 400


def test_azp_naming_another_client_is_rejected_even_with_one_audience(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    # OIDC Core 3.1.3.7: if azp is present, it must be our client ID.
    assert _callback_with_claims(client, snaptrade, signer, azp="other") == 400


def test_multiple_audiences_with_our_azp_are_accepted(
    client: TestClient, snaptrade: respx.MockRouter, signer: Signer
) -> None:
    snaptrade.get("https://api.snaptrade.com/authorizations").respond(json=[])
    snaptrade.get("https://api.snaptrade.com/accounts/all").respond(json={"results": []})
    assert _callback_with_claims(client, snaptrade, signer, aud=["test-client", "other"], azp="test-client") == 303


def test_overlong_subject_is_rejected(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    assert _callback_with_claims(client, snaptrade, signer, sub="s" * 65) == 400


def test_overlong_email_is_dropped_not_stored(client: TestClient, snaptrade: respx.MockRouter, signer: Signer) -> None:
    snaptrade.get("https://api.snaptrade.com/authorizations").respond(json=[])
    snaptrade.get("https://api.snaptrade.com/accounts/all").respond(json={"results": []})
    assert _callback_with_claims(client, snaptrade, signer, email="e" * 400 + "@x.com") == 303
    with SessionLocal() as db:
        assert db.scalars(select(User)).one().email is None


def test_wrong_algorithm_is_rejected_before_any_key_lookup() -> None:
    """The header check stops HS256/none tokens before we fetch SnapTrade's keys (cheap + no amplification)."""
    from app.services.id_token import IdTokenError, verify_id_token

    class NoLookups:
        def signing_key(self, kid: str) -> dict[str, object]:
            raise AssertionError("must not look up keys for a token with the wrong algorithm")

    hs256 = jwt.encode(
        {"sub": SUB, "nonce": "n"},
        "shared-secret-xxxxxxxxxxxxxxxxxxxxxxxx",
        algorithm="HS256",
        headers={"kid": "key-1"},
    )
    with pytest.raises(IdTokenError, match="algorithm"):
        verify_id_token(hs256, "n", disco=NoLookups())  # type: ignore[arg-type]
