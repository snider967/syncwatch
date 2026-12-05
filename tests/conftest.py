"""Shared test setup.

Environment variables are set BEFORE the app is imported, because settings and the DB
engine are created at import time. Every SnapTrade HTTP call is mocked with respx.
"""

import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

_tmp = Path(tempfile.mkdtemp(prefix="syncwatch-tests-"))
os.environ.update(
    {
        "SNAPTRADE_CLIENT_ID": "test-client",
        "SNAPTRADE_CLIENT_SECRET": "test-secret",
        "SNAPTRADE_CONSUMER_KEY": "test-consumer-key",
        "BASE_URL": "http://testserver",
        # Set TEST_DATABASE_URL to run the suite against Postgres (CI does; see .github/workflows/ci.yml).
        "DATABASE_URL": os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{(_tmp / 'test.db').as_posix()}",
        "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "SESSION_SECRET": "test-session-secret-not-for-production",
    }
)

import jwt  # noqa: E402
import pytest  # noqa: E402
import respx  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from jwt.algorithms import RSAAlgorithm  # noqa: E402

from app.db import Base, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.security import auth_limiter, webhook_limiter  # noqa: E402
from app.services.discovery import discovery  # noqa: E402

ISSUER = "https://api.snaptrade.com"
AUTHZ = "https://dashboard.snaptrade.com/oauth/authorize"
TOKEN_URL = "https://api.snaptrade.com/oauth/token/"
REVOKE_URL = "https://api.snaptrade.com/oauth/revoke_token/"
JWKS_URL = "https://api.snaptrade.com/.well-known/jwks.json"
API = "https://api.snaptrade.com"
SUB = "e474391b-01a0-4eaf-8b3b-3d9c546b790c"

DISCOVERY_DOC = {
    "issuer": ISSUER,
    "authorization_endpoint": AUTHZ,
    "token_endpoint": TOKEN_URL,
    "revocation_endpoint": REVOKE_URL,
    "jwks_uri": JWKS_URL,
    "code_challenge_methods_supported": ["S256"],
}


class Signer:
    """An RSA key pair standing in for SnapTrade's ID-token signing key."""

    def __init__(self, kid: str = "key-1"):
        self.kid = kid
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def jwk(self) -> dict[str, Any]:
        jwk: dict[str, Any] = RSAAlgorithm.to_jwk(self.private_key.public_key(), as_dict=True)
        jwk.update({"kid": self.kid, "alg": "RS256", "use": "sig"})
        return jwk

    def id_token(self, nonce: str, **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "sub": SUB,
            "aud": "test-client",
            "iat": now,
            "exp": now + 300,
            "auth_time": now,
            "nonce": nonce,
            "email": "vivian@example.com",
            "email_verified": True,
        }
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": self.kid})


@pytest.fixture(scope="session")
def signer() -> Signer:
    return Signer()


@pytest.fixture(autouse=True)
def fresh_state() -> Iterator[None]:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    discovery.reset()
    auth_limiter.reset()
    webhook_limiter.reset()
    from app.routes.webhooks import resync_limiter

    resync_limiter.reset()
    from app.services.sync import reset_auto_refresh_backoff

    reset_auto_refresh_backoff()
    return


@pytest.fixture
def snaptrade(signer: Signer) -> Iterator[respx.MockRouter]:
    """Mock SnapTrade's discovery + JWKS. Tests add token/API routes as needed."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{ISSUER}/.well-known/openid-configuration").respond(json=DISCOVERY_DOC)
        router.get(JWKS_URL).respond(json={"keys": [signer.jwk()]})
        yield router


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, follow_redirects=False)


def sample_connection(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": "conn-1",
        "created_date": "2026-01-01T00:00:00Z",
        "brokerage": {"name": "Sandbox", "display_name": "SnapTrade Sandbox", "maintenance_mode": False},
        "name": "Connection-1",
        "type": "read",
        "disabled": False,
        "disabled_date": None,
    }
    item.update(overrides)
    return item


def sample_account(synced: str, **overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "kind": "investment",
        "id": "acct-1",
        "connection_id": "conn-1",
        "display_name": "Sandbox Margin",
        "masked_account_number": "****8443",
        "status": "open",
        "is_paper": True,
        "sync_status": {
            "transactions": {"initial_sync_completed": True, "last_successful_sync": "2026-12-04"},
            "positions": synced,
            "balances": synced,
            "orders": synced,
        },
    }
    item.update(overrides)
    return item


def sign_in(client: TestClient, router: respx.MockRouter, signer: Signer, **id_claims: Any) -> None:
    """Run the whole sign-in flow against the mocks."""
    from urllib.parse import parse_qs, urlparse

    resp = client.get("/auth/login")
    params = parse_qs(urlparse(resp.headers["location"]).query)
    state, nonce = params["state"][0], params["nonce"][0]
    router.post(TOKEN_URL).respond(
        json={
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 3600,
            "token_type": "Bearer",
            "scope": "openid email read webhook",
            "id_token": signer.id_token(nonce, **id_claims),
        }
    )
    resp = client.get("/auth/callback", params={"code": "code-1", "state": state, "iss": ISSUER})
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"] == "/dashboard"
