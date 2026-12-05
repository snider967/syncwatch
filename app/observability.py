"""Request logging and startup checks.

Request logs record method, path, status, duration and a request ID, but never the query
string: the OAuth callback carries `code` and `state` there. That's also why uvicorn's own
access log is turned off (`--no-access-log` in render.yaml), since it prints full URLs.
"""

import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable

from fastapi import Request, Response

from app.config import Settings

log = logging.getLogger("syncwatch.request")

_REQUEST_ID_OK = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


async def request_logging_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    # Reuse an upstream request ID (Render sends one) if it looks sane; otherwise make one.
    incoming = request.headers.get("x-request-id", "")
    request_id = incoming if _REQUEST_ID_OK.match(incoming) else secrets.token_hex(8)
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("request_id=%s %s %s -> unhandled error", request_id, request.method, request.url.path)
        raise
    duration_ms = (time.perf_counter() - start) * 1000
    response.headers["X-Request-ID"] = request_id
    if not request.url.path.startswith("/healthz"):  # keep-alive pings would drown everything else
        log.info(
            "request_id=%s %s %s -> %s in %.0fms",
            request_id,
            request.method,
            request.url.path,  # path only, never the query string
            response.status_code,
            duration_ms,
        )
    return response


class ConfigError(RuntimeError):
    pass


def check_settings(settings: Settings) -> list[str]:
    """Return problems with the configuration. Over HTTPS (i.e. deployed) they are fatal."""
    problems: list[str] = []
    if not settings.token_encryption_key:
        problems.append("TOKEN_ENCRYPTION_KEY is not set.")
    if len(settings.session_secret) < 32:
        problems.append("SESSION_SECRET must be at least 32 characters.")
    if not settings.snaptrade_client_id or not settings.snaptrade_client_secret:
        problems.append("SNAPTRADE_CLIENT_ID / SNAPTRADE_CLIENT_SECRET are not set (sign-in will be disabled).")
    if not settings.snaptrade_consumer_key:
        problems.append("SNAPTRADE_CONSUMER_KEY is not set (webhooks will be rejected).")
    if settings.is_https and settings.database_url.startswith("sqlite"):
        problems.append("DATABASE_URL points at SQLite; Render's disk is wiped on every deploy.")
    if settings.base_url.endswith("/"):
        problems.append("BASE_URL must not end with '/' (the callback URL must match exactly).")
    return problems


FATAL_IN_PRODUCTION = ("TOKEN_ENCRYPTION_KEY", "SESSION_SECRET", "DATABASE_URL", "BASE_URL")


def validate_settings(settings: Settings) -> None:
    problems = check_settings(settings)
    for p in problems:
        logging.getLogger("syncwatch.config").warning("config: %s", p)
    if settings.is_https:
        fatal = [p for p in problems if p.startswith(FATAL_IN_PRODUCTION)]
        if fatal:
            raise ConfigError("Refusing to start with unsafe configuration: " + " ".join(fatal))
