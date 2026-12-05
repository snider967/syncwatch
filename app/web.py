"""Shared helpers for routes: templates, the signed-in user, error pages."""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import User, WebSession, utcnow
from app.security import load_session
from app.services.health import ConnectionHealth, relative_time

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
STATIC_DIR = Path(__file__).parent / "static"


@lru_cache
def asset_version(name: str) -> str:
    """Short content hash for cache-busting: style.css?v=<hash> can be cached for a year."""
    return hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:10]


def asset_url(name: str) -> str:
    return f"/static/{name}?v={asset_version(name)}"


templates.env.globals["asset_url"] = asset_url
templates.env.globals["relative_time"] = lambda when: relative_time(when, utcnow())


def time_tag(when: datetime | None) -> Markup:
    """'3 hours ago', with the exact UTC time in a tooltip and a machine-readable datetime."""
    text = relative_time(when, utcnow())
    if when is None:
        return escape(text)
    exact = when.strftime("%d %b %Y, %H:%M UTC")
    return Markup('<time datetime="{}" title="{}">{}</time>').format(when.isoformat(), exact, text)


templates.env.globals["time_tag"] = time_tag


def _iso(when: datetime | None) -> str:
    return when.strftime("%Y-%m-%d %H:%M UTC") if when else "never"


def support_text(h: ConnectionHealth) -> str:
    """A plain-text summary a user can paste into a support ticket. Masked numbers only."""
    c = h.connection
    lines = [
        f"Brokerage: {c.brokerage_name}",
        f"Connection ID: {c.connection_id}",
        f"Status: {h.status.value}" + (f" (disabled {_iso(c.disabled_date)})" if c.disabled_date else ""),
        f"Oldest open-account sync: {_iso(h.last_successful_sync)}",
        f"Checked with SnapTrade: {_iso(c.last_checked_at)}",
    ]
    for a in h.accounts:
        acct = a.account
        lines.append(
            f"- {acct.name or 'Account'} {acct.masked_number or ''}: holdings {_iso(acct.holdings_last_sync)}, "
            f"transactions through {acct.transactions_last_sync or 'n/a'} ({a.note})"
        )
    return "\n".join(lines)


templates.env.globals["support_text"] = support_text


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
            "base_url": settings.base_url.rstrip("/"),
            **context,
        },
        status_code=status_code,
    )


def error_page(request: Request, viewer: Viewer, title: str, message: str, status_code: int = 400) -> HTMLResponse:
    return render(request, "error.html", viewer, status_code=status_code, title=title, message=message)
