"""OAuth/OIDC discovery and JWKS, fetched from SnapTrade and cached in memory.

We read endpoint URLs from the discovery document instead of hard-coding them
(SnapTrade's guide doesn't list the paths, and they could change).
"""

import contextlib
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import get_settings

DISCOVERY_TTL_SECONDS = 3600
# Don't refetch JWKS more than once a minute, so a flood of tokens with made-up `kid`s
# can't turn us into a request amplifier against SnapTrade.
JWKS_MIN_REFETCH_SECONDS = 60
# Refresh the key set daily, so a key SnapTrade withdraws (e.g. after a compromise) stops being
# trusted. If the refresh fails, the cached keys keep sign-in working through the outage.
JWKS_TTL_SECONDS = 24 * 3600


class DiscoveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class OAuthEndpoints:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str
    jwks_uri: str


class DiscoveryClient:
    def __init__(self, http: httpx.Client | None = None):
        self._http = http or httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0))
        self._lock = threading.Lock()
        self._endpoints: OAuthEndpoints | None = None
        self._endpoints_at = 0.0
        self._jwks: dict[str, Any] | None = None
        self._jwks_at = 0.0
        self._last_unknown_kid_refetch = -float(JWKS_MIN_REFETCH_SECONDS)

    def endpoints(self) -> OAuthEndpoints:
        with self._lock:
            if self._endpoints and time.monotonic() - self._endpoints_at < DISCOVERY_TTL_SECONDS:
                return self._endpoints
            issuer = get_settings().snaptrade_issuer.rstrip("/")
            try:
                resp = self._http.get(f"{issuer}/.well-known/openid-configuration")
                resp.raise_for_status()
                meta = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise DiscoveryError("Could not load SnapTrade's OpenID configuration.") from exc
            if meta.get("issuer") != issuer:
                # Mix-up defence: the document must describe the issuer we expect.
                raise DiscoveryError("Discovery document issuer does not match the configured issuer.")
            try:
                self._endpoints = OAuthEndpoints(
                    issuer=meta["issuer"],
                    authorization_endpoint=meta["authorization_endpoint"],
                    token_endpoint=meta["token_endpoint"],
                    revocation_endpoint=meta["revocation_endpoint"],
                    jwks_uri=meta["jwks_uri"],
                )
            except KeyError as exc:
                raise DiscoveryError(f"Discovery document is missing {exc}.") from exc
            if "S256" not in meta.get("code_challenge_methods_supported", ["S256"]):
                raise DiscoveryError("SnapTrade no longer advertises PKCE S256.")
            urls = (
                self._endpoints.authorization_endpoint,
                self._endpoints.token_endpoint,
                self._endpoints.revocation_endpoint,
                self._endpoints.jwks_uri,
            )
            if not all(isinstance(u, str) and u.startswith("https://") for u in urls):
                self._endpoints = None
                raise DiscoveryError("Discovery document lists a non-HTTPS endpoint.")
            self._endpoints_at = time.monotonic()
            return self._endpoints

    def signing_key(self, kid: str) -> dict[str, Any]:
        """Return the JWK with this `kid`, refetching the JWKS once if it's unknown (key rotation)."""
        key = self._find_key(kid)
        if key is not None:
            return key
        with self._lock:
            now = time.monotonic()
            too_soon = now - self._last_unknown_kid_refetch < JWKS_MIN_REFETCH_SECONDS
            if not too_soon:
                self._last_unknown_kid_refetch = now
        if not too_soon:
            self._fetch_jwks()
            key = self._find_key(kid)
            if key is not None:
                return key
        raise DiscoveryError("ID token was signed with an unknown key.")

    def _find_key(self, kid: str) -> dict[str, Any] | None:
        with self._lock:
            jwks = self._jwks
            expired = jwks is not None and time.monotonic() - self._jwks_at > JWKS_TTL_SECONDS
        if jwks is None:
            self._fetch_jwks()
        elif expired:
            # Keep the cached keys during an outage rather than break sign-in.
            with contextlib.suppress(DiscoveryError):
                self._fetch_jwks()
        with self._lock:
            jwks = self._jwks
        for key in (jwks or {}).get("keys", []):
            if key.get("kid") == kid:
                return dict(key)
        return None

    def _fetch_jwks(self) -> None:
        uri = self.endpoints().jwks_uri
        try:
            resp = self._http.get(uri)
            resp.raise_for_status()
            jwks = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise DiscoveryError("Could not load SnapTrade's signing keys.") from exc
        keys = jwks.get("keys") if isinstance(jwks, dict) else None
        if not isinstance(keys, list):
            raise DiscoveryError("SnapTrade's key set is malformed.")
        jwks = {"keys": [k for k in keys if isinstance(k, dict)]}
        with self._lock:
            self._jwks = jwks
            self._jwks_at = time.monotonic()

    def reset(self) -> None:
        with self._lock:
            self._endpoints = None
            self._jwks = None
            self._endpoints_at = self._jwks_at = 0.0
            self._last_unknown_kid_refetch = -float(JWKS_MIN_REFETCH_SECONDS)


discovery = DiscoveryClient()
