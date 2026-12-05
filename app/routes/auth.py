"""Sign in with SnapTrade: /auth/login, /auth/callback, /auth/logout."""

import logging
import re
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import AuthAttempt, User, utcnow
from app.security import (
    auth_limiter,
    clear_session_cookie,
    client_ip,
    create_session,
    csrf_ok,
    destroy_session,
    purge_expired,
    set_session_cookie,
)
from app.services import id_token as id_token_service
from app.services import oauth as oauth_service
from app.services import sync as sync_service
from app.services.retention import purge_abandoned_users
from app.services.tokens import save_tokens
from app.web import error_page, get_viewer

router = APIRouter(prefix="/auth")
log = logging.getLogger("syncwatch.auth")

ATTEMPT_TTL = timedelta(minutes=10)
STATE_SHAPE = re.compile(r"[A-Za-z0-9_-]{1,128}")  # URL-safe base64, fits auth_attempts.state


@router.get("/login")
def login(request: Request, db: Session = Depends(get_db)) -> Response:
    viewer = get_viewer(request, db)
    if not auth_limiter.allow(f"login:{client_ip(request)}"):
        return error_page(request, viewer, "Slow down", "Too many sign-in attempts. Wait a minute.", 429)

    settings = get_settings()
    if not settings.snaptrade_client_id or not settings.snaptrade_client_secret:
        return error_page(request, viewer, "Not configured", "This deployment has no SnapTrade OAuth app yet.", 503)

    response = RedirectResponse("about:blank", status_code=303)
    ws = viewer.session
    if ws is None:
        # A pre-login session lets us bind the attempt to this browser (login CSRF defence).
        cookie, ws = create_session(db)
        set_session_cookie(response, cookie)

    # Housekeeping: drop expired attempts and sessions (from any browser).
    db.execute(delete(AuthAttempt).where(AuthAttempt.created_at < utcnow() - ATTEMPT_TTL))
    purge_expired(db)
    purge_abandoned_users(db, utcnow())
    pkce = oauth_service.new_pkce()
    attempt = AuthAttempt(
        state=oauth_service.new_state(),
        web_session_hash=ws.id_hash,
        code_verifier=pkce.verifier,
        nonce=oauth_service.new_nonce(),
    )
    try:
        url = oauth_service.oauth_client.authorization_url(
            state=attempt.state, code_challenge=pkce.challenge, nonce=attempt.nonce
        )
    except oauth_service.OAuthError:  # discovery outages arrive as TransientOAuthError
        db.rollback()
        log.warning("could not build authorization URL: SnapTrade discovery unavailable")
        return error_page(request, viewer, "SnapTrade unavailable", "Couldn't reach SnapTrade. Try again.", 502)
    db.add(attempt)
    db.commit()
    response.headers["location"] = url
    return response


def _consume_attempt(db: Session, state: str, session_hash: str) -> AuthAttempt | None:
    """Atomically mark the attempt used. Only one request can ever win (single UPDATE)."""
    now = utcnow()
    result = db.execute(
        update(AuthAttempt)
        .where(
            AuthAttempt.state == state,
            AuthAttempt.web_session_hash == session_hash,
            AuthAttempt.consumed_at.is_(None),
            AuthAttempt.created_at >= now - ATTEMPT_TTL,
        )
        .values(consumed_at=now)
    )
    db.commit()
    if getattr(result, "rowcount", 0) != 1:
        return None
    return db.get(AuthAttempt, state)


@router.get("/callback")
def callback(request: Request, db: Session = Depends(get_db)) -> Response:
    viewer = get_viewer(request, db)
    if not auth_limiter.allow(f"callback:{client_ip(request)}"):
        return error_page(request, viewer, "Slow down", "Too many sign-in attempts. Wait a minute.", 429)

    q = request.query_params
    state = q.get("state")
    # State is checked first, even for error callbacks, so nobody can inject results into this browser.
    # Only the shape new_state() makes reaches the database: Postgres rejects a NUL byte in a
    # query parameter, which would otherwise turn a crafted ?state= into a 500.
    if not state or not STATE_SHAPE.fullmatch(state) or viewer.session is None:
        return error_page(request, viewer, "Sign-in failed", "Missing or unknown sign-in state. Please start again.")
    attempt = _consume_attempt(db, state, viewer.session.id_hash)
    if attempt is None:
        return error_page(
            request,
            viewer,
            "Sign-in failed",
            "This sign-in link is invalid, expired or already used. Please start again.",
        )

    settings = get_settings()
    # RFC 9207: SnapTrade advertises `authorization_response_iss_parameter_supported`, so if an
    # `iss` comes back it must be SnapTrade's (defends against mix-up attacks).
    iss = q.get("iss")
    if iss is not None and iss.rstrip("/") != settings.snaptrade_issuer.rstrip("/"):
        return error_page(request, viewer, "Sign-in failed", "The response came from an unexpected issuer.")

    if "error" in q:
        if q.get("error") == "access_denied":
            return error_page(
                request, viewer, "Access not granted", "You declined access at SnapTrade, so nothing was connected."
            )
        return error_page(request, viewer, "Sign-in failed", "SnapTrade reported an error. Please try again.")

    code = q.get("code")
    if not code:
        return error_page(request, viewer, "Sign-in failed", "SnapTrade didn't return an authorization code.")

    try:
        tokens = oauth_service.oauth_client.exchange_code(code=code, code_verifier=attempt.code_verifier)
    except oauth_service.OAuthError as exc:
        log.warning("code exchange failed: %s", exc)
        return error_page(request, viewer, "Sign-in failed", "SnapTrade didn't accept the sign-in. Please try again.")

    try:
        identity = id_token_service.verify_id_token(tokens.raw.get("id_token"), attempt.nonce)
    except id_token_service.IdTokenError as exc:
        log.warning("id token rejected: %s", exc)
        return error_page(request, viewer, "Sign-in failed", "We couldn't verify your identity with SnapTrade.")

    user = db.scalars(select(User).where(User.snaptrade_sub == identity.sub)).first()
    if user is None:
        user = User(snaptrade_sub=identity.sub)
        db.add(user)
    user.email = identity.email
    user.email_verified = identity.email_verified
    user.last_login_at = utcnow()
    db.flush()  # assigns user.id
    save_tokens(db, user.id, tokens)  # the raw id_token is not stored anywhere

    # Rotate the session at login (session-fixation defence).
    destroy_session(db, viewer.session)
    purge_expired(db)
    cookie, _ = create_session(db, user_id=user.id)
    db.commit()

    try:
        sync_service.refresh_user_snapshots(db, user.id)
    except Exception:
        # Signed in fine; the dashboard shows a retry message (without retrying straight away).
        db.rollback()
        log.exception("initial snapshot refresh failed")
        sync_service.note_auto_refresh_failed(user.id)

    response = RedirectResponse("/dashboard", status_code=303)
    set_session_cookie(response, cookie)
    return response


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form(""), db: Session = Depends(get_db)) -> Response:
    viewer = get_viewer(request, db)
    if not csrf_ok(viewer.session, csrf_token):
        return error_page(request, viewer, "Request expired", "Please reload the page and try again.", 403)
    destroy_session(db, viewer.session)
    db.commit()
    response = RedirectResponse("/", status_code=303)
    clear_session_cookie(response)
    return response
