"""The OAuth 2.0 authorization-code + PKCE client for SnapTrade.

The request shapes mirror SnapTrade's own Python SDK helper (snaptrade_client/oauth.py):
form-encoded bodies, HTTP Basic client authentication with the client secret. We use
httpx instead of the SDK helper so we can tell error types apart (see DECISIONS D-004).
"""

import base64
import hashlib
import logging
import secrets
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import get_settings
from app.services.discovery import DiscoveryClient, DiscoveryError, OAuthEndpoints, discovery

log = logging.getLogger("syncwatch.oauth")


class OAuthError(RuntimeError):
    """Base class. Never include tokens in the message."""


class InvalidGrantError(OAuthError):
    """The refresh token / code is expired, revoked or already used: the user must sign in again."""


class TransientOAuthError(OAuthError):
    """Network failure or 5xx: keep the saved tokens and try again later."""


@dataclass
class PkcePair:
    verifier: str
    challenge: str


@dataclass
class TokenResponse:
    access_token: str
    refresh_token: str | None
    expires_in: int | None
    scope: str
    raw: dict[str, Any] = field(repr=False)

    def __repr__(self) -> str:  # keep tokens out of logs and tracebacks
        return f"TokenResponse(scope={self.scope!r}, expires_in={self.expires_in!r})"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def new_pkce() -> PkcePair:
    # 32 random bytes -> 43-char verifier, the minimum length RFC 7636 allows, as the SDK does.
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return PkcePair(verifier=verifier, challenge=challenge)


def new_state() -> str:
    return _b64url(secrets.token_bytes(24))


def new_nonce() -> str:
    return _b64url(secrets.token_bytes(32))


class SnapTradeOAuthClient:
    def __init__(self, http: httpx.Client | None = None, disco: DiscoveryClient | None = None):
        self._http = http or httpx.Client(timeout=httpx.Timeout(15.0, connect=5.0))
        self._disco = disco or discovery

    # --- Step 1: send the user to SnapTrade -----------------------------------------
    def authorization_url(self, *, state: str, code_challenge: str, nonce: str) -> str:
        settings = get_settings()
        endpoint = self._endpoints().authorization_endpoint
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": settings.snaptrade_client_id,
                "redirect_uri": settings.redirect_uri,
                "scope": settings.oauth_scopes,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                # The SDK helper does not add a nonce; OIDC needs one to bind the ID token to this attempt.
                "nonce": nonce,
            }
        )
        sep = "&" if urllib.parse.urlparse(endpoint).query else "?"
        return f"{endpoint}{sep}{query}"

    # --- Step 2: exchange the code -----------------------------------------------------
    def exchange_code(self, *, code: str, code_verifier: str) -> TokenResponse:
        settings = get_settings()
        return self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.snaptrade_client_id,
                "redirect_uri": settings.redirect_uri,
                "code_verifier": code_verifier,
            }
        )

    # --- Refresh (tokens rotate: the old refresh token dies) ---------------------------
    def refresh(self, *, refresh_token: str) -> TokenResponse:
        return self._token_request(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": get_settings().snaptrade_client_id,
            }
        )

    # --- Revoke ------------------------------------------------------------------------
    def revoke(self, *, refresh_token: str) -> None:
        """Revoking the refresh token also kills its paired access token."""
        endpoint = self._endpoints().revocation_endpoint
        self._post(
            endpoint,
            {
                "token": refresh_token,
                "token_type_hint": "refresh_token",
                "client_id": get_settings().snaptrade_client_id,
            },
        )

    # --- internals ---------------------------------------------------------------------
    def _endpoints(self) -> OAuthEndpoints:
        # A discovery failure is an outage like any other: callers treat it as "try again later".
        try:
            return self._disco.endpoints()
        except DiscoveryError as exc:
            raise TransientOAuthError(str(exc)) from exc

    def _token_request(self, body: dict[str, str]) -> TokenResponse:
        raw = self._post(self._endpoints().token_endpoint, body)
        access_token = raw.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise OAuthError("Token response did not include an access_token.")
        refresh_token = raw.get("refresh_token")
        expires_in = raw.get("expires_in")
        scope = raw.get("scope")
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token if isinstance(refresh_token, str) and refresh_token else None,
            expires_in=expires_in if isinstance(expires_in, int) else None,
            scope=scope if isinstance(scope, str) else "",
            raw=raw,
        )

    def _post(self, url: str, body: dict[str, str]) -> dict[str, Any]:
        settings = get_settings()
        try:
            resp = self._http.post(
                url,
                data=body,
                auth=(settings.snaptrade_client_id, settings.snaptrade_client_secret),  # client_secret_basic
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise TransientOAuthError("Could not reach SnapTrade's OAuth server.") from exc

        if resp.status_code >= 500:
            raise TransientOAuthError(f"SnapTrade's OAuth server returned {resp.status_code}.")
        payload: dict[str, Any] = {}
        if resp.content:
            try:
                parsed = resp.json()
                payload = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                payload = {}
        if resp.status_code >= 400:
            error = str(payload.get("error", "unknown_error"))
            if error == "invalid_grant":
                raise InvalidGrantError("The authorization is no longer valid (invalid_grant).")
            if error == "invalid_client":
                # Our credentials are wrong (rotated secret, typo in Render's env): every user is affected,
                # so say so loudly. Users keep their tokens; this isn't their fault.
                log.error("SnapTrade rejected the OAuth client credentials: check SNAPTRADE_CLIENT_ID/SECRET")
            # Only the OAuth error code is surfaced: error_description can echo request data.
            raise OAuthError(f"OAuth request failed: {resp.status_code} {error}.")
        return payload


oauth_client = SnapTradeOAuthClient()
