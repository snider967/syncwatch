"""FastAPI application factory."""

import logging
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.db import SessionLocal
from app.observability import request_logging_middleware, validate_settings
from app.routes import auth, dashboard, webhooks
from app.security import apply_security_headers, security_headers_middleware
from app.web import Viewer, error_page, get_viewer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# httpx logs every outbound URL at INFO. None of ours carry secrets, but keep logs to what we chose to log.
logging.getLogger("httpx").setLevel(logging.WARNING)


# Render sets RENDER_GIT_COMMIT on every deploy: "which version is live?" is one request away.
VERSION = os.environ.get("RENDER_GIT_COMMIT", "dev")[:7]


def _viewer_or_anonymous(request: Request) -> Viewer:
    """Error pages keep the signed-in header when possible, but never fail because of it."""
    try:
        with SessionLocal() as db:
            viewer = get_viewer(request, db)
            if viewer.user is not None:
                db.expunge(viewer.user)
            if viewer.session is not None:
                db.expunge(viewer.session)
            return viewer
    except Exception:
        return Viewer(None, None)


def create_app() -> FastAPI:
    # No /docs or /openapi.json: this is a website, not a public API.
    validate_settings(get_settings())
    app = FastAPI(
        title="SyncWatch",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # FastAPI's built-in OpenTelemetry spans record `url.query`, which on /auth/callback holds the
        # OAuth code and state. Off explicitly, so setting FASTAPI_OTEL_AUTO_CONFIGURE can't start exporting it.
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
    )
    app.middleware("http")(security_headers_middleware)
    app.middleware("http")(request_logging_middleware)  # added last = runs first, so it times everything
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(webhooks.router)

    # HEAD too: uptime monitors (e.g. UptimeRobot's free plan) probe with HEAD by default.
    @app.api_route("/healthz", methods=["GET", "HEAD"])
    def healthz() -> JSONResponse:
        """Liveness only, for Render's health check (every ~5 s) and the keep-alive ping. Deliberately
        no database query: one every 5 s would keep Neon's free compute from ever scaling to zero and
        use up its monthly allowance halfway through the month (D-039). A DB outage also shouldn't make
        Render restart a healthy process."""
        return JSONResponse({"status": "ok", "version": VERSION})

    @app.api_route("/healthz/db", methods=["GET", "HEAD"])
    def healthz_db() -> JSONResponse:
        """Readiness including the database, for manual checks after a deploy."""
        try:
            with SessionLocal() as db:
                db.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "degraded", "db": "unreachable", "version": VERSION}, status_code=503)
        return JSONResponse({"status": "ok", "version": VERSION})

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> HTMLResponse | JSONResponse:
        # Async handlers run on the event loop: the viewer lookup (a DB query) goes to the threadpool.
        if request.url.path.startswith("/webhooks"):
            return JSONResponse({"ok": False}, status_code=exc.status_code)
        title = "Page not found" if exc.status_code == 404 else "Something went wrong"
        return error_page(
            request,
            await run_in_threadpool(_viewer_or_anonymous, request),
            title,
            "Head back to the start page.",
            exc.status_code,
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> Response:
        # The traceback is logged by the request middleware; the user gets a calm page, not a stack trace.
        # Starlette runs this handler outside every middleware, so add the security headers here.
        if request.url.path.startswith("/webhooks"):
            # non-2xx: SnapTrade will retry
            return apply_security_headers(request, JSONResponse({"ok": False}, status_code=500))
        page = error_page(
            request,
            await run_in_threadpool(_viewer_or_anonymous, request),
            "Something went wrong",
            "SyncWatch hit an unexpected error. It has been logged. Please try again in a moment.",
            500,
        )
        return apply_security_headers(request, page)

    return app


app = create_app()
