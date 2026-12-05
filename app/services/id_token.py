"""Verify the OpenID Connect ID token SnapTrade returns at code exchange.

Checks (SnapTrade OAuth guide, section 6): RS256 signature against the JWKS key whose
`kid` matches, `iss`, `aud` = our client_id, `exp`, a recent `iat`, and our `nonce`.
"""

import time
from dataclasses import dataclass
from typing import Any

import jwt

from app.config import get_settings
from app.security import constant_time_equals
from app.services.discovery import DiscoveryClient, DiscoveryError, discovery

MAX_TOKEN_AGE_SECONDS = 300  # "iat is not implausibly old" - same 5 minutes as SnapTrade's example
LEEWAY_SECONDS = 30  # tolerate small clock differences between us and SnapTrade


class IdTokenError(ValueError):
    pass


@dataclass(frozen=True)
class Identity:
    sub: str
    email: str | None
    email_verified: bool


def verify_id_token(id_token: Any, expected_nonce: str, disco: DiscoveryClient | None = None) -> Identity:
    disco = disco or discovery
    settings = get_settings()
    if not isinstance(id_token, str) or not id_token:
        raise IdTokenError("Missing ID token.")

    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise IdTokenError("Malformed ID token.") from exc
    # Pin the algorithm: never let the token choose (blocks "alg": "none" / HS256 key-confusion tricks).
    if header.get("alg") != "RS256":
        raise IdTokenError("Unexpected ID token algorithm.")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise IdTokenError("ID token has no key ID.")

    try:
        jwk = disco.signing_key(kid)
        public_key = jwt.PyJWK.from_dict(jwk, algorithm="RS256").key
    except (DiscoveryError, jwt.PyJWTError) as exc:
        raise IdTokenError("Could not find the key that signed the ID token.") from exc

    try:
        claims: dict[str, Any] = jwt.decode(
            id_token,
            key=public_key,
            algorithms=["RS256"],
            audience=settings.snaptrade_client_id,
            issuer=settings.snaptrade_issuer.rstrip("/"),
            leeway=LEEWAY_SECONDS,
            options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
        )
    except jwt.PyJWTError as exc:
        raise IdTokenError(f"ID token failed verification: {type(exc).__name__}.") from exc

    iat = claims.get("iat")
    if not isinstance(iat, int | float) or time.time() - iat > MAX_TOKEN_AGE_SECONDS + LEEWAY_SECONDS:
        raise IdTokenError("ID token is too old.")

    # OIDC Core 3.1.3.7: with several audiences, `azp` must be present and name us; and whenever
    # `azp` is present, it must name us (a token issued to another client isn't for us).
    aud = claims.get("aud")
    azp = claims.get("azp")
    if isinstance(aud, list) and len(aud) > 1 and azp != settings.snaptrade_client_id:
        raise IdTokenError("ID token has multiple audiences but azp is not this app.")
    if azp is not None and azp != settings.snaptrade_client_id:
        raise IdTokenError("ID token was issued to another client (azp).")

    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not constant_time_equals(nonce, expected_nonce):
        raise IdTokenError("ID token nonce does not match this sign-in attempt.")

    sub = claims.get("sub")
    if not isinstance(sub, str) or not 0 < len(sub) <= 64:  # a UUID; must fit users.snaptrade_sub
        raise IdTokenError("ID token has no usable subject.")

    email = claims.get("email")
    return Identity(
        sub=sub,
        email=email if isinstance(email, str) and len(email) <= 320 else None,
        # Only trust the address when SnapTrade says it's verified.
        email_verified=claims.get("email_verified") is True,
    )
