"""Landing page, health dashboard, refresh, settings and disconnect."""

import logging
from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_db
from app.models import (
    OAuthToken,
    utcnow,
)
from app.security import clear_session_cookie, csrf_ok
from app.services import sync as sync_service
from app.services.alerts import send_broken_alerts
from app.services.demo import build_demo
from app.services.oauth import OAuthError, oauth_client
from app.services.retention import delete_user_data
from app.services.snaptrade_api import SnapTradeApiError
from app.services.tokens import ApiUnauthorized, ReauthRequired, load_refresh_token, user_lock
from app.web import Viewer, error_page, get_viewer, render

router = APIRouter()
log = logging.getLogger("syncwatch.dashboard")


def _signed_out(request: Request, db: Session, viewer: Viewer) -> Response:
    """Tokens are gone (expired or revoked elsewhere): end the session and explain."""
    if viewer.session is not None:
        db.delete(viewer.session)
        db.commit()
    response = error_page(
        request,
        Viewer(None, None),
        "Please sign in again",
        "SnapTrade no longer accepts this app's access (it may have expired or been revoked in the "
        "SnapTrade Dashboard). Sign in again to keep monitoring.",
        401,
    )
    clear_session_cookie(response)
    return response


@router.api_route("/", methods=["GET", "HEAD"])
def index(request: Request, db: Session = Depends(get_db)) -> Response:
    viewer = get_viewer(request, db)
    if viewer.user is not None:
        return RedirectResponse("/dashboard", status_code=303)
    return render(request, "index.html", viewer)


def _after_response(background: BackgroundTasks) -> sync_service.AlertScheduler:
    return lambda user_id, ids: background.add_task(send_broken_alerts, user_id, ids)


@router.get("/dashboard")
def dashboard(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)) -> Response:
    viewer = get_viewer(request, db)
    if viewer.user is None:
        return RedirectResponse("/", status_code=303)
    load_error = None
    unreachable = "Couldn't load your connections from SnapTrade just now. Try “Refresh status” in a minute."
    if not sync_service.needs_auto_refresh(viewer.user, get_settings().auto_refresh_minutes):
        pass
    elif sync_service.auto_refresh_backing_off(viewer.user.id):
        # A sync failed moments ago: show what we have rather than wait on SnapTrade again.
        load_error = unreachable
    else:
        try:
            sync_service.refresh_user_snapshots(db, viewer.user.id, schedule_alerts=_after_response(background))
        except ReauthRequired:
            return _signed_out(request, db, viewer)
        except (SnapTradeApiError, ApiUnauthorized, OAuthError):
            db.rollback()
            sync_service.note_auto_refresh_failed(viewer.user.id)
            load_error = unreachable
    connections = sync_service.build_dashboard(db, viewer.user.id)
    return render(
        request,
        "dashboard.html",
        viewer,
        connections=connections,
        names={h.connection.connection_id: h.connection.brokerage_name for h in connections},
        events=sync_service.recent_events(db, viewer.user.id, limit=25),
        load_error=load_error,
        notice=request.query_params.get("notice"),
        stale_after_hours=get_settings().stale_after_hours,
        last_synced_at=viewer.user.last_synced_at,
        webhooks_enabled=_has_webhook_scope(db, viewer.user.id),
    )


def _has_webhook_scope(db: Session, user_id: int) -> bool:
    row = db.get(OAuthToken, user_id)
    return row is not None and "webhook" in row.scope.split()


@router.get("/privacy")
def privacy(request: Request, db: Session = Depends(get_db)) -> Response:
    return render(request, "privacy.html", get_viewer(request, db))


@router.get("/robots.txt")
def robots() -> Response:
    # Nothing here is useful to search engines except the landing and demo pages.
    rules = ["User-agent: *", "Allow: /$", "Allow: /demo", "Allow: /privacy", "Disallow: /"]
    return Response("\n".join(rules) + "\n", media_type="text/plain")


@router.get("/demo")
def demo(request: Request, db: Session = Depends(get_db)) -> Response:
    """Public demo with labelled fixture data in every state. No sign-in, no SnapTrade calls."""
    viewer = get_viewer(request, db)
    data = build_demo(utcnow())
    return render(
        request,
        "dashboard.html",
        viewer,
        demo=True,
        connections=data.connections,
        names=data.names,
        events=data.events,
        load_error=None,
        notice=None,
        stale_after_hours=get_settings().stale_after_hours,
        last_synced_at=data.last_synced_at,
    )


@router.post("/dashboard/refresh")
def refresh(
    request: Request, background: BackgroundTasks, csrf_token: str = Form(""), db: Session = Depends(get_db)
) -> Response:
    viewer = get_viewer(request, db)
    if viewer.user is None:
        return RedirectResponse("/", status_code=303)
    if not csrf_ok(viewer.session, csrf_token):
        return error_page(request, viewer, "Request expired", "Please reload the page and try again.", 403)

    user = viewer.user
    cooldown = timedelta(seconds=get_settings().refresh_cooldown_seconds)
    if user.last_manual_refresh_at and utcnow() - user.last_manual_refresh_at < cooldown:
        return RedirectResponse("/dashboard?notice=cooldown", status_code=303)
    user.last_manual_refresh_at = utcnow()
    db.commit()
    # This re-reads data from SnapTrade's API. It deliberately does NOT call SnapTrade's
    # "refresh connection" endpoint, which is billed per call (DECISIONS D-009).
    try:
        sync_service.refresh_user_snapshots(db, user.id, schedule_alerts=_after_response(background))
    except ReauthRequired:
        return _signed_out(request, db, viewer)
    except (SnapTradeApiError, ApiUnauthorized, OAuthError):
        db.rollback()
        sync_service.note_auto_refresh_failed(user.id)  # so the redirect doesn't try (and wait) again
        return RedirectResponse("/dashboard?notice=refresh_failed", status_code=303)
    return RedirectResponse("/dashboard?notice=refreshed", status_code=303)


@router.get("/settings")
def settings_page(request: Request, db: Session = Depends(get_db)) -> Response:
    viewer = get_viewer(request, db)
    if viewer.user is None:
        return RedirectResponse("/", status_code=303)
    return render(request, "settings.html", viewer, error=None, notice=request.query_params.get("notice"))


@router.post("/settings/alerts")
def update_alerts(
    request: Request, csrf_token: str = Form(""), alerts_opt_in: str = Form(""), db: Session = Depends(get_db)
) -> Response:
    viewer = get_viewer(request, db)
    if viewer.user is None:
        return RedirectResponse("/", status_code=303)
    if not csrf_ok(viewer.session, csrf_token):
        return error_page(request, viewer, "Request expired", "Please reload the page and try again.", 403)
    viewer.user.alerts_opt_in = alerts_opt_in == "on"
    db.commit()
    return RedirectResponse("/settings?notice=saved", status_code=303)


@router.post("/settings/disconnect")
def disconnect(
    request: Request, csrf_token: str = Form(""), confirm: str = Form(""), db: Session = Depends(get_db)
) -> Response:
    viewer = get_viewer(request, db)
    if viewer.user is None:
        return RedirectResponse("/", status_code=303)
    if not csrf_ok(viewer.session, csrf_token):
        return error_page(request, viewer, "Request expired", "Please reload the page and try again.", 403)
    if confirm != "yes":  # the browser enforces the checkbox too; this covers non-browser clients
        return render(
            request,
            "settings.html",
            viewer,
            status_code=400,
            notice=None,
            error="Tick the box to confirm. Nothing was changed.",
        )

    user = viewer.user
    # Hold the same lock as token refresh, so a refresh can't rotate in a new pair mid-disconnect.
    with user_lock(user.id):
        db.expire_all()
        # Across instances, lock the token row too (Postgres), exactly like a refresh does.
        db.scalars(select(OAuthToken).where(OAuthToken.user_id == user.id).with_for_update()).first()
        refresh_token = load_refresh_token(db, user.id)
        if refresh_token is not None:
            try:
                oauth_client.revoke(refresh_token=refresh_token)
            except OAuthError as exc:
                log.warning("revocation failed: %s", exc)
                # Be honest: nothing was disconnected, and nothing was deleted.
                return render(
                    request,
                    "settings.html",
                    viewer,
                    status_code=502,
                    notice=None,
                    error=(
                        "SnapTrade didn't confirm the disconnect, so your access is still active and no data "
                        "was deleted. Please try again, or revoke SyncWatch in the SnapTrade Dashboard."
                    ),
                )
        with sync_service.sync_lock(user.id):  # never mid-way through a sync's write
            delete_user_data(db, user)
            db.commit()

    response = render(request, "disconnected.html", Viewer(None, None), revoked=refresh_token is not None)
    clear_session_cookie(response)
    return response
