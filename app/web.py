"""Shared helpers for routes: templates, the signed-in user, error pages."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, WebSession, utcnow
from app.security import load_session
from app.services.health import relative_time

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["relative_time"] = lambda when: relative_time(when, utcnow())


@dataclass
class Viewer:
    session: WebSession | None
    user: User | None


def get_viewer(request: Request, db: Session) -> Viewer:
    ws = load_session(request, db)
    user = db.get(User, ws.user_id) if ws and ws.user_id else None
    return Viewer(session=ws, user=user)


def render(request: Request, name: str, viewer: Viewer, status_code: int = 200, **context: Any) -> HTMLResponse:
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        name,
        {
            "user": viewer.user,
            "csrf_token": viewer.session.csrf_token if viewer.session else "",
            "dashboard_url": settings.snaptrade_dashboard_url,
            "alerts_configured": settings.alerts_configured,
            **context,
        },
        status_code=status_code,
    )


def error_page(request: Request, viewer: Viewer, title: str, message: str, status_code: int = 400) -> HTMLResponse:
    return render(request, "error.html", viewer, status_code=status_code, title=title, message=message)
