"""Optional email alerts when a connection breaks.

Rules (DECISIONS D-022):
* off unless SMTP is configured (SMTP_HOST + ALERT_FROM_EMAIL);
* opt-in per user, and only to an address SnapTrade marked as verified;
* at most one email per connection per ALERT_COOLDOWN_HOURS;
* the email names the brokerage and links to SyncWatch. No account numbers or balances.

Sending is best-effort: a failure is logged and never breaks the webhook or the sync.
"""

import logging
import smtplib
import ssl
from collections.abc import Callable
from datetime import timedelta
from email.message import EmailMessage

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.models import ConnectionSnapshot, User, utcnow

log = logging.getLogger("syncwatch.alerts")

Sender = Callable[[EmailMessage, Settings], None]


def smtp_send(message: EmailMessage, settings: Settings) -> None:
    context = ssl.create_default_context()
    if settings.smtp_port == 465:
        with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=context, timeout=10) as smtp:
            _login_and_send(smtp, message, settings)
    else:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
            smtp.starttls(context=context)  # never send credentials or mail in clear text
            _login_and_send(smtp, message, settings)


def _login_and_send(smtp: smtplib.SMTP, message: EmailMessage, settings: Settings) -> None:
    if settings.smtp_username:
        smtp.login(settings.smtp_username, settings.smtp_password)
    smtp.send_message(message)


# Swappable in tests.
sender: Sender = smtp_send


def build_message(to: str, brokerage: str, settings: Settings) -> EmailMessage:
    # Brokerage names come from an API: keep them to one printable line (header-injection safe).
    brokerage = " ".join(brokerage.split())[:100] or "brokerage"
    msg = EmailMessage()
    msg["Subject"] = f"SyncWatch: your {brokerage} connection is broken"
    msg["From"] = settings.alert_from_email
    msg["To"] = to
    base = settings.base_url.rstrip("/")
    msg.set_content(
        f"Your {brokerage} connection in SnapTrade stopped working. Apps using it are showing "
        "the last cached data until it's reconnected.\n\n"
        f"What to do: reconnect {brokerage} in the SnapTrade Dashboard ({settings.snaptrade_dashboard_url}).\n"
        "This often happens after a password change or an expired brokerage session.\n\n"
        f"See details: {base}/dashboard\n\n"
        f"You're getting this because you turned on alerts in SyncWatch. Turn them off: {base}/settings\n"
    )
    return msg


def maybe_alert_broken(db: Session, user_id: int, connection_id: str, send: Sender | None = None) -> bool:
    """Send a 'connection broken' email if every rule allows it. Returns True if one was sent."""
    settings = get_settings()
    if not settings.alerts_configured:
        return False
    user = db.get(User, user_id)
    if user is None or not user.alerts_opt_in or not user.email or not user.email_verified:
        return False
    conn = db.scalars(
        select(ConnectionSnapshot).where(
            ConnectionSnapshot.user_id == user_id, ConnectionSnapshot.connection_id == connection_id
        )
    ).first()
    if conn is None:
        return False
    now = utcnow()
    previous = conn.last_alert_sent_at
    # Claim the cooldown slot BEFORE sending, with one conditional UPDATE: a webhook alert and a
    # dashboard sync can race, and only one of them may win (same pattern as _consume_attempt).
    claimed = db.execute(
        update(ConnectionSnapshot)
        .where(
            ConnectionSnapshot.id == conn.id,
            or_(
                ConnectionSnapshot.last_alert_sent_at.is_(None),
                ConnectionSnapshot.last_alert_sent_at <= now - timedelta(hours=settings.alert_cooldown_hours),
            ),
        )
        .values(last_alert_sent_at=now)
    )
    db.commit()
    if getattr(claimed, "rowcount", 0) != 1:
        return False

    try:
        (send or sender)(build_message(user.email, conn.brokerage_name, settings), settings)
    except Exception as exc:  # SMTP down, bad credentials... never break the caller
        log.warning("alert email failed: %s", type(exc).__name__)
        # Give the slot back so the next break or sync can try again (only if nobody re-claimed it).
        db.execute(
            update(ConnectionSnapshot)
            .where(ConnectionSnapshot.id == conn.id, ConnectionSnapshot.last_alert_sent_at == now)
            .values(last_alert_sent_at=previous)
        )
        db.commit()
        return False
    log.info("alert email sent for a broken connection")
    return True


def send_broken_alerts(user_id: int, connection_ids: list[str]) -> None:
    """Background-task entry point: own DB session, never raises."""
    from app.db import SessionLocal  # local import keeps this module free of engine side effects

    with SessionLocal() as db:
        for connection_id in connection_ids:
            maybe_alert_broken(db, user_id, connection_id)
