"""Security helpers: token encryption, browser sessions, CSRF, rate limiting, headers."""

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import timedelta

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Request, Response
from itsdangerous import BadSignature, URLSafeSerializer
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import WebSession, utcnow

# ---------------------------------------------------------------------------
# Token encryption (refresh + access tokens at rest)
# ---------------------------------------------------------------------------


class TokenCipher:
    """Fernet = AES-128-CBC + HMAC-SHA256 with a timestamp. The key lives only in an env var."""

    def __init__(self, key: str):
        if not key:
            raise RuntimeError("TOKEN_ENCRYPTION_KEY is not set.")
        self._fernet = Fernet(key.encode())

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode()).decode()
        except InvalidToken as exc:  # wrong key or tampered value
            raise RuntimeError("Stored token could not be decrypted.") from exc


def get_cipher() -> TokenCipher:
    return TokenCipher(get_settings().token_encryption_key)


# ---------------------------------------------------------------------------
# Browser sessions
# ---------------------------------------------------------------------------
# The cookie carries a random 256-bit ID, signed with SESSION_SECRET so tampered
# cookies are rejected before touching the DB. The DB stores only SHA-256(ID), so a
# leaked database can't be replayed as live session cookies.


def cookie_name(settings: Settings) -> str:
    # The __Host- prefix forces Secure, Path=/ and no Domain, but browsers only allow it over HTTPS.
    return "__Host-syncwatch" if settings.is_https else "syncwatch_session"


def _serializer(settings: Settings) -> URLSafeSerializer:
    if not settings.session_secret:
        raise RuntimeError("SESSION_SECRET is not set.")
    return URLSafeSerializer(settings.session_secret, salt="syncwatch-session")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def load_session(request: Request, db: Session) -> WebSession | None:
    settings = get_settings()
    raw = request.cookies.get(cookie_name(settings))
    if not raw:
        return None
    try:
        session_id = _serializer(settings).loads(raw)
    except BadSignature:
        return None
    if not isinstance(session_id, str):
        return None
    ws = db.get(WebSession, _hash(session_id))
    if ws is None or ws.expires_at <= utcnow():
        return None
    return ws


ANONYMOUS_SESSION_TTL = timedelta(hours=1)  # pre-login sessions only need to outlive one sign-in


def create_session(db: Session, user_id: int | None = None) -> tuple[str, WebSession]:
    """Create a new session row. Returns (signed cookie value, row). Caller commits."""
    settings = get_settings()
    session_id = secrets.token_urlsafe(32)
    ttl = timedelta(hours=settings.session_ttl_hours) if user_id is not None else ANONYMOUS_SESSION_TTL
    ws = WebSession(
        id_hash=_hash(session_id),
        user_id=user_id,
        csrf_token=secrets.token_urlsafe(32),
        expires_at=utcnow() + ttl,
    )
    db.add(ws)
    return _serializer(settings).dumps(session_id), ws


def destroy_session(db: Session, ws: WebSession | None) -> None:
    if ws is not None:
        db.delete(ws)


def purge_expired(db: Session) -> None:
    db.execute(delete(WebSession).where(WebSession.expires_at <= utcnow()))


def set_session_cookie(response: Response, cookie_value: str) -> None:
    settings = get_settings()
    response.set_cookie(
        cookie_name(settings),
        cookie_value,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        secure=settings.is_https,
        samesite="lax",  # sent on the top-level redirect back from SnapTrade, not on cross-site POSTs
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(cookie_name(settings), path="/", secure=settings.is_https, httponly=True)


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


def constant_time_equals(a: str, b: str) -> bool:
    """Timing-safe string comparison. hmac.compare_digest raises TypeError on non-ASCII str,
    so compare UTF-8 bytes: attacker-supplied input must give False, never a 500."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def csrf_ok(ws: WebSession | None, submitted: str | None) -> bool:
    """Synchronizer-token check for state-changing POST forms."""
    if ws is None or not submitted:
        return False
    return constant_time_equals(ws.csrf_token, submitted)


# ---------------------------------------------------------------------------
# Rate limiting (in-memory, per process)
# ---------------------------------------------------------------------------


class SlidingWindowLimiter:
    """Allow at most `limit` hits per `window` seconds per key.

    In-memory, so it's per process: fine for one Render instance, and documented as a
    limitation (a shared store such as Redis would be needed to scale out).
    """

    SWEEP_EVERY = 1000  # calls between sweeps of idle keys

    def __init__(self, limit: int, window_seconds: float):
        self.limit = limit
        self.window = window_seconds
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._calls = 0

    def _sweep(self, now: float) -> None:
        # Without this, every IP ever seen keeps an entry forever: a slow memory leak.
        idle = [k for k, hits in self._hits.items() if not hits or now - hits[-1] > self.window]
        for k in idle:
            del self._hits[k]

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._calls += 1
            if self._calls % self.SWEEP_EVERY == 0:
                self._sweep(now)
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] > self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


auth_limiter = SlidingWindowLimiter(limit=20, window_seconds=60)
webhook_limiter = SlidingWindowLimiter(limit=300, window_seconds=60)


def client_ip(request: Request) -> str:
    # Render's proxy appends the address it saw to X-Forwarded-For. Anything to the left of
    # that came from the client and can be forged, so for rate limiting we take the LAST entry.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------

CSP = (
    "default-src 'self'; "
    "img-src 'self' https: data:; "  # brokerage logos are served from SnapTrade's S3 bucket
    "style-src 'self'; "
    "script-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def apply_security_headers(request: Request, response: Response) -> Response:
    """Shared by the middleware and the 500 handler (which Starlette runs outside all middleware)."""
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    # Isolate our window from cross-origin openers, and stop other sites embedding our resources.
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    if get_settings().is_https:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    path = request.url.path
    if path.startswith("/static/") and request.query_params.get("v"):
        # Versioned asset URLs change whenever the file does, so they can be cached "forever".
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif not path.startswith("/static/"):
        # Pages can show account data and carry CSRF tokens: never store them in shared caches.
        response.headers.setdefault("Cache-Control", "no-store")
    return response


async def security_headers_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    return apply_security_headers(request, await call_next(request))
