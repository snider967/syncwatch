"""POST /webhooks/snaptrade: verify, store, acknowledge fast, re-sync in the background."""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.db import SessionLocal, get_db
from app.security import SlidingWindowLimiter, client_ip, webhook_limiter
from app.services import alerts
from app.services import sync as sync_service
from app.services import webhooks as webhook_service

router = APIRouter()
log = logging.getLogger("syncwatch.webhooks")

MAX_BODY_BYTES = 64 * 1024
# A daily sync sends one ACCOUNT_HOLDINGS_UPDATED per account; re-sync a user at most twice a minute.
resync_limiter = SlidingWindowLimiter(limit=2, window_seconds=60)


def resync_user(user_id: int) -> None:
    """Runs after the response is sent, with its own DB session."""
    db = SessionLocal()
    try:
        sync_service.refresh_user_snapshots(db, user_id)
    except Exception as exc:  # the next dashboard load or webhook will try again
        db.rollback()
        log.warning("background resync failed for user %s: %s", user_id, type(exc).__name__)
    finally:
        db.close()


def alert_user(user_id: int, connection_id: str) -> None:
    """Runs after resync_user (same response, tasks run in order), so the snapshot is as fresh as we
    can get it. Only alert if the dashboard would show the connection as Broken."""
    db = SessionLocal()
    try:
        if sync_service.is_broken_now(db, user_id, connection_id):
            alerts.maybe_alert_broken(db, user_id, connection_id)
    finally:
        db.close()


async def _read_capped(request: Request) -> bytes | None:
    """Read at most MAX_BODY_BYTES, without buffering an oversized body first. None = too big."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/webhooks/snaptrade")
async def receive(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)) -> JSONResponse:
    if not webhook_limiter.allow(client_ip(request)):
        return JSONResponse({"ok": False}, status_code=429)
    body = await _read_capped(request)
    if body is None:
        return JSONResponse({"ok": False}, status_code=413)

    try:
        payload = webhook_service.verify_and_parse(body, request.headers.get("Signature"))
    except webhook_service.WebhookRejected as exc:
        log.warning("webhook rejected: %s", exc.reason)
        return JSONResponse({"ok": False, "error": exc.reason}, status_code=exc.status_code)

    # Synchronous DB work: run it in the threadpool, not on the event loop, which every other request
    # shares (a slow or waking Neon database would otherwise stall the whole server).
    outcome = await run_in_threadpool(webhook_service.store_event, db, payload)
    if (
        outcome.stored
        and outcome.user_id is not None
        and outcome.event_type in webhook_service.RESYNC_EVENTS
        and resync_limiter.allow(str(outcome.user_id))
    ):
        background.add_task(resync_user, outcome.user_id)
    connection_id = payload.get("connectionId")
    if outcome.stored and outcome.user_id and outcome.event_type == "CONNECTION_BROKEN" and connection_id:
        background.add_task(alert_user, outcome.user_id, str(connection_id))
    # 200 for stored, duplicate, unknown-user and untracked events alike: retrying wouldn't help.
    return JSONResponse({"ok": True, "result": outcome.reason})
